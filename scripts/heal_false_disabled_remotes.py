# -*- coding: utf-8 -*-
"""Two-way reconciler: Astra quota ↔ main-panel enable/disable.

Catches BOTH directions of the false-state bug:

A) Volume NOT finished on Astra, but remote is disabled
   → re-enable (configs exist but never ping)
   Only when every unique remote probed OK and projected usage is clearly
   under the limit (never enable on incomplete/miss evidence).

B) Volume REALLY finished, but Astra still shows remaining
   → raise meters from live∪local high-water, recount, enforce → limited,
     then freeze remotes.
   Projected usage = Σ coeff × max(db, last_remote_raw, live_unique).
   Shared remotes contribute stored meters only (never full shared live).

C) Astra already limited/expired, but remotes still enabled
   → freeze remotes

Safety (no shared-remote damage, no invented zeros):
  - Shared remotes (owners ≥ ``--shared-min``, default 8) are never
    enabled/disabled and never used as live truth for exhaustion.
  - Timeouts / hard probe miss → keep local floor; do not flip that remote.
  - Force local adapter (clear worker_id) so a dead worker lease cannot stall.
  - Never calls ``reset_usage`` (would zero traffic).
  - B wins over A when both could match; freeze wins over enable on same key.

Run on the live master:

  cd /opt/astra/backend && set -a && . /opt/astra/.env && set +a
  export PYTHONPATH=/opt/astra/backend
  .venv/bin/python /opt/astra/scripts/heal_false_disabled_remotes.py
  .venv/bin/python /opt/astra/scripts/heal_false_disabled_remotes.py --apply
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

_BACKEND = Path(__file__).resolve().parents[1] / "backend"
if _BACKEND.is_dir() and str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))


_DISABLED_STATUSES = frozenset(
    {"disabled", "limited", "expired", "inactive", "off", "false"}
)
_ONLINE_USER = frozenset({"active", "on_hold"})
_CUT_USER = frozenset({"limited", "expired", "disabled"})


@dataclass
class AccRow:
    account_id: int
    user_id: int
    username: str
    user_status: str
    used: int
    data_limit: int
    panel_id: int
    panel_name: str
    panel_type: str
    worker_id: int | None
    remote: str
    remote_id: str | None
    db_used: int
    last_remote_raw: int = 0
    # Meter-only row: has traffic but no probeable remote (still counts for B)
    meter_only: bool = False


@dataclass
class ProbeHit:
    status: str
    raw: dict | None
    links: int
    live_used: int
    numeric_id: int | None
    error: str | None


@dataclass
class PlanRow:
    user: str
    user_id: int
    panel_id: int
    panel: str
    worker_id: int | None
    remote: str
    remote_status: str | None
    live_used: int | None
    shared_owners: int
    action: str
    error: str | None = None


@dataclass
class UserVerdict:
    user_id: int
    username: str
    astra_status: str
    astra_used: int
    data_limit: int
    live_raw_unique: int
    live_weighted_unique: int
    unique_probed: int
    unique_miss: int
    action: str  # ok | enable_remotes | exhaust_astra | freeze_remotes | skip
    detail: str = ""


@dataclass
class Totals:
    users: int = 0
    accounts: int = 0
    remotes_probed: int = 0
    enabled: int = 0
    frozen: int = 0
    exhausted: int = 0
    planned_enable: int = 0
    planned_freeze: int = 0
    planned_exhaust: int = 0
    already_ok: int = 0
    skip_shared: int = 0
    miss: int = 0
    failed: int = 0
    plan: list[PlanRow] = field(default_factory=list)
    user_verdicts: list[UserVerdict] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)


def _h(b: int) -> str:
    b = int(b or 0)
    if abs(b) >= 1024**3:
        return f"{b / 1024**3:.3f}GB"
    if abs(b) >= 1024**2:
        return f"{b / 1024**2:.2f}MB"
    if abs(b) >= 1024:
        return f"{b / 1024:.1f}KB"
    return f"{b}B"


def _status_str(val) -> str:
    if val is None:
        return ""
    if hasattr(val, "value"):
        return str(val.value or "").strip().lower()
    return str(val).strip().lower()


def _is_disabled_status(st: str, raw: dict | None) -> bool:
    s = (st or "").strip().lower()
    if s in _DISABLED_STATUSES:
        return True
    if isinstance(raw, dict):
        if raw.get("disabled") is True or raw.get("is_disabled") is True:
            return True
        for key in ("user", "obj", "data"):
            nested = raw.get(key)
            if isinstance(nested, dict):
                if nested.get("disabled") is True or nested.get("is_disabled") is True:
                    return True
                ns = _status_str(nested.get("status"))
                if ns in _DISABLED_STATUSES:
                    return True
    return False


def _numeric_id(raw: dict | None, remote_id: str | None) -> int | None:
    if remote_id and str(remote_id).strip().isdigit():
        return int(str(remote_id).strip())
    if not isinstance(raw, dict):
        return None
    for key in ("id", "user_id"):
        v = raw.get(key)
        if v is not None and str(v).strip().isdigit():
            return int(str(v).strip())
    for nest in ("user", "obj", "data"):
        d = raw.get(nest)
        if isinstance(d, dict):
            for key in ("id", "user_id"):
                v = d.get(key)
                if v is not None and str(v).strip().isdigit():
                    return int(str(v).strip())
    return None


def _live_from_result(res, raw: dict | None) -> int:
    used = int(getattr(res, "used_traffic", 0) or 0)
    if used > 0:
        return used
    if isinstance(raw, dict):
        for key in ("used_traffic", "used", "upload", "download"):
            v = raw.get(key)
            if v is None:
                continue
            try:
                n = int(v)
            except (TypeError, ValueError):
                continue
            if n > 0:
                return n
        # some panels split up/down
        try:
            up = int(raw.get("up") or raw.get("upload") or 0)
            down = int(raw.get("down") or raw.get("download") or 0)
            if up + down > 0:
                return up + down
        except (TypeError, ValueError):
            pass
    return max(0, used)


def _force_local(panel) -> None:
    try:
        object.__setattr__(panel, "worker_id", None)
    except Exception:  # noqa: BLE001
        try:
            panel.worker_id = None  # type: ignore[misc]
        except Exception:  # noqa: BLE001
            pass
    if isinstance(getattr(panel, "__dict__", None), dict):
        panel.__dict__["worker_id"] = None
        panel.__dict__.pop("worker", None)


def _prime_panel(panel) -> None:
    for key in (
        "id",
        "name",
        "type",
        "base_url",
        "username",
        "password",
        "api_token",
        "meta",
        "is_active",
        "worker_id",
        "preferred_worker_id",
    ):
        getattr(panel, key, None)


async def _probe_remote(panel, uname: str, timeout: float) -> ProbeHit:
    """Prefer get_usage (fast status+bytes); fall back to subscription links."""
    from app.adapters.factory import get_adapter

    _force_local(panel)
    adapter = get_adapter(panel)
    try:
        getter = getattr(adapter, "get_subscription_links", None)
        usage = getattr(adapter, "get_usage", None)
        res = None
        # Usage-first: cheaper and enough for enable/exhaust verdicts
        if callable(usage):
            try:
                res = await asyncio.wait_for(usage(uname, uname), timeout=timeout)
            except Exception:  # noqa: BLE001
                res = None
        if res is None and callable(getter):
            res = await asyncio.wait_for(getter(uname), timeout=timeout)
        if res is None:
            return ProbeHit("", None, 0, -1, None, "no probe method")

        raw = getattr(res, "raw", None)
        raw_d = raw if isinstance(raw, dict) else None
        st = _status_str(getattr(res, "remote_status", None))
        links = getattr(res, "links", None) or []
        n = len(links) if isinstance(links, list) else 0
        live = _live_from_result(res, raw_d)
        # If usage path had no traffic, one links fetch (rare)
        if live <= 0 and callable(getter) and callable(usage) and n == 0:
            try:
                lres = await asyncio.wait_for(getter(uname), timeout=timeout)
                if getattr(lres, "success", False):
                    live = max(live, _live_from_result(lres, getattr(lres, "raw", None) if isinstance(getattr(lres, "raw", None), dict) else None))
                    if not st:
                        st = _status_str(getattr(lres, "remote_status", None))
                    links = getattr(lres, "links", None) or []
                    n = len(links) if isinstance(links, list) else 0
                    if raw_d is None and isinstance(getattr(lres, "raw", None), dict):
                        raw_d = lres.raw
            except Exception:  # noqa: BLE001
                pass
        nid = _numeric_id(raw_d, getattr(res, "remote_id", None))
        if not getattr(res, "success", False):
            err = (getattr(res, "error", None) or "probe fail")[:160]
            # still return status/live if present — disabled users often 200 with body
            return ProbeHit(st, raw_d, n, live if live > 0 else -1, nid, err)
        return ProbeHit(st, raw_d, n, live, nid, None)
    except Exception as exc:  # noqa: BLE001
        return ProbeHit("", None, 0, -1, None, f"{type(exc).__name__}: {exc}"[:200])
    finally:
        close = getattr(adapter, "close", None)
        if callable(close):
            try:
                await close()
            except Exception:  # noqa: BLE001
                pass


async def _set_disabled(
    panel, uname: str, numeric_id: int | None, disabled: bool, timeout: float
) -> tuple[bool, str]:
    from app.adapters.factory import get_adapter
    from app.adapters.base import UserPayload

    _force_local(panel)
    adapter = get_adapter(panel)
    try:
        uid = numeric_id
        if uid is None and hasattr(adapter, "_resolve_numeric_user_id"):
            try:
                uid = await asyncio.wait_for(
                    adapter._resolve_numeric_user_id(uname, hint=None),  # type: ignore[attr-defined]
                    timeout=timeout,
                )
            except Exception as exc:  # noqa: BLE001
                uid = None
                resolve_err = f"resolve id: {exc}"[:120]
            else:
                resolve_err = ""
        else:
            resolve_err = ""

        if uid is not None and hasattr(adapter, "_set_disabled_by_id"):
            res = await asyncio.wait_for(
                adapter._set_disabled_by_id(int(uid), bool(disabled)),  # type: ignore[attr-defined]
                timeout=timeout,
            )
            if getattr(res, "success", False):
                return True, ""
            err = (getattr(res, "error", None) or "disabled api failed")[:160]
        else:
            err = resolve_err or "no _set_disabled_by_id"

        modify = getattr(adapter, "modify_user", None)
        if callable(modify):
            payload = UserPayload(
                username=uname,
                status="disabled" if disabled else "active",
                data_limit=0,
                expire=None,
            )
            try:
                res = await asyncio.wait_for(modify(payload), timeout=timeout)
            except TypeError:
                res = await asyncio.wait_for(modify(uname, payload), timeout=timeout)
            if getattr(res, "success", False):
                return True, ""
            return False, (getattr(res, "error", None) or err or "modify failed")[:160]
        return False, err[:160]
    except Exception as exc:  # noqa: BLE001
        return False, f"{type(exc).__name__}: {exc}"[:200]
    finally:
        close = getattr(adapter, "close", None)
        if callable(close):
            try:
                await close()
            except Exception:  # noqa: BLE001
                pass


async def _candidate_user_ids(
    db,
    *,
    usernames: list[str],
    user_ids: list[int],
    limit_users: int,
    online_only: bool = False,
    cut_only: bool = False,
    remaining_first: bool = False,
) -> list[int]:
    """Online-with-remaining OR limited/expired — both need checking."""
    from sqlalchemy import text

    params: dict = {"lim": int(limit_users)}
    if online_only:
        filters = ["u.status IN ('active', 'on_hold')"]
    elif cut_only:
        filters = ["u.status IN ('limited', 'expired')"]
    else:
        filters = ["u.status IN ('active', 'on_hold', 'limited', 'expired')"]
    if usernames:
        filters.append("u.username = ANY(:unames)")
        params["unames"] = list(usernames)
    if user_ids:
        filters.append("u.id = ANY(:uids)")
        params["uids"] = [int(x) for x in user_ids]

    # Priority (default): cut users first (fast freeze), then online remaining (A+B).
    # ``remaining_first`` flips that so false-remaining (B) is hunted earlier.
    if remaining_first or online_only:
        order_case = """
          CASE
            WHEN u.status IN ('active', 'on_hold')
                 AND u.data_limit > 0
                 AND u.used_traffic + (50 * 1024 * 1024) < u.data_limit THEN 0
            WHEN u.status IN ('active', 'on_hold') THEN 1
            WHEN u.status IN ('limited', 'expired') THEN 2
            WHEN u.data_limit > 0 AND u.used_traffic >= u.data_limit THEN 2
            ELSE 3
          END
        """
    else:
        order_case = """
          CASE
            WHEN u.status IN ('limited', 'expired') THEN 0
            WHEN u.data_limit > 0 AND u.used_traffic >= u.data_limit THEN 0
            WHEN u.status IN ('active', 'on_hold')
                 AND u.data_limit > 0
                 AND u.used_traffic + (50 * 1024 * 1024) < u.data_limit THEN 1
            ELSE 2
          END
        """
    sql = f"""
        SELECT u.id
        FROM users u
        WHERE {' AND '.join(filters)}
          AND EXISTS (
            SELECT 1
            FROM panel_accounts pa
            JOIN panels p ON p.id = pa.panel_id
            WHERE pa.user_id = u.id
              AND pa.status IN ('active', 'error', 'pending')
              AND pa.remote_username IS NOT NULL AND trim(pa.remote_username) <> ''
              AND p.is_active = true
              AND p.type <> 'astra'
          )
        ORDER BY
          {order_case},
          u.id
        LIMIT :lim
    """
    rows = (await db.execute(text(sql), params)).all()
    return [int(r[0]) for r in rows]


async def _load_batch(
    db, uids: list[int]
) -> tuple[list[AccRow], dict[int, object], dict[tuple[int, str], int]]:
    from sqlalchemy import select, text
    from sqlalchemy.orm import selectinload

    from app.models.user import PanelAccount, PanelAccountStatus

    accounts = list(
        (
            await db.execute(
                select(PanelAccount)
                .where(
                    PanelAccount.user_id.in_(uids),
                    PanelAccount.status.in_(
                        [
                            PanelAccountStatus.active,
                            PanelAccountStatus.error,
                            PanelAccountStatus.pending,
                        ]
                    ),
                )
                .options(
                    selectinload(PanelAccount.panel),
                    selectinload(PanelAccount.user),
                )
            )
        )
        .scalars()
        .all()
    )
    panel_ids = sorted({int(a.panel_id) for a in accounts if a.panel_id})
    shared: dict[tuple[int, str], int] = {}
    if panel_ids:
        srows = (
            await db.execute(
                text(
                    """
                    SELECT panel_id, lower(trim(remote_username)) AS r, count(*)::int
                    FROM panel_accounts
                    WHERE panel_id = ANY(:pids)
                      AND remote_username IS NOT NULL AND trim(remote_username) <> ''
                      AND status IN ('active', 'error', 'pending')
                    GROUP BY 1, 2
                    """
                ),
                {"pids": panel_ids},
            )
        ).all()
        shared = {(int(p), str(r)): int(c) for p, r, c in srows}

    panels: dict[int, object] = {}
    rows: list[AccRow] = []
    for a in accounts:
        panel = a.panel
        if panel is None or not getattr(panel, "is_active", True):
            continue
        ptype = str(getattr(getattr(panel, "type", None), "value", panel.type) or "")
        if ptype == "astra":
            continue
        uname = (a.remote_username or "").strip()
        db_used = int(a.used_traffic or 0)
        last_raw = int(getattr(a, "last_remote_raw", 0) or 0)
        # Keep meter-only rows (NULL remote but real traffic) for direction B
        if not uname and max(db_used, last_raw) <= 0:
            continue
        meter_only = not bool(uname)
        pid = int(panel.id)
        if not meter_only:
            if pid not in panels:
                _prime_panel(panel)
                try:
                    db.expunge(panel)
                except Exception:  # noqa: BLE001
                    pass
                panels[pid] = panel
            else:
                panel = panels[pid]
        user = a.user
        rows.append(
            AccRow(
                account_id=int(a.id),
                user_id=int(a.user_id),
                username=str(getattr(user, "username", "") or ""),
                user_status=_status_str(getattr(user, "status", None)),
                used=int(getattr(user, "used_traffic", 0) or 0),
                data_limit=int(getattr(user, "data_limit", 0) or 0),
                panel_id=pid,
                panel_name=str(getattr(panel, "name", "") or pid),
                panel_type=ptype,
                worker_id=(
                    int(getattr(panel, "worker_id", None))
                    if getattr(panel, "worker_id", None) is not None
                    else None
                ),
                remote=uname or f"__meter_{a.id}",
                remote_id=(a.remote_id or None),
                db_used=db_used,
                last_remote_raw=last_raw,
                meter_only=meter_only,
            )
        )
    return rows, panels, shared


async def _apply_exhaust(
    uid: int,
    live_by_account: dict[int, int],
) -> tuple[bool, str, str]:
    """Raise meters from live → recount → enforce. Returns (ok, before, after)."""
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from app.core.database import AsyncSessionLocal
    from app.models.user import PanelAccount, User, UserStatus
    from app.services.orchestrator import (
        enforce_user_quota,
        recount_user_used_traffic,
        sync_modify_user,
    )
    from app.services.panel_usage_bulk import QUOTA_FROZEN_MARK

    async with AsyncSessionLocal() as db:
        user = (
            await db.execute(
                select(User)
                .where(User.id == int(uid))
                .options(selectinload(User.panel_accounts), selectinload(User.groups))
            )
        ).scalar_one_or_none()
        if user is None:
            return False, "", "user missing"
        before = (
            f"{_status_str(user.status)} used={_h(int(user.used_traffic or 0))}"
            f"/{_h(int(user.data_limit or 0))}"
        )
        accounts = list(
            (
                await db.execute(
                    select(PanelAccount).where(PanelAccount.user_id == int(uid))
                )
            )
            .scalars()
            .all()
        )
        raised = 0
        for acc in accounts:
            live = live_by_account.get(int(acc.id))
            if live is None or live < 0:
                # Still lift from last_remote_raw floor when apply map omitted it
                floor = int(getattr(acc, "last_remote_raw", 0) or 0)
                cur = int(acc.used_traffic or 0)
                if floor > cur:
                    acc.used_traffic = floor
                    raised += 1
                continue
            cur = int(acc.used_traffic or 0)
            floor = max(int(live), int(getattr(acc, "last_remote_raw", 0) or 0))
            if floor > cur:
                acc.used_traffic = int(floor)
                if hasattr(acc, "last_remote_raw"):
                    acc.last_remote_raw = max(
                        int(getattr(acc, "last_remote_raw", 0) or 0), int(live)
                    )
                raised += 1
        if raised == 0 and not live_by_account:
            return False, before, "no live meters"
        # Raise path: allow_shrink False is fine (monotonic). Still call enforce.
        await recount_user_used_traffic(db, user, accounts, allow_shrink=False)
        await enforce_user_quota(db, user)
        after_st = _status_str(user.status)
        after = f"{after_st} used={_h(int(user.used_traffic or 0))}/{_h(int(user.data_limit or 0))}"
        if after_st in _CUT_USER:
            for acc in accounts:
                if not (acc.error_message or "").startswith("ASTRA_QUOTA"):
                    acc.error_message = QUOTA_FROZEN_MARK
        await db.commit()
        # Push freeze to remotes
        if after_st in _CUT_USER:
            try:
                await sync_modify_user(
                    db,
                    user,
                    skip_nginx_sync=True,
                    freeze_fast=True,
                    remote_timeout=12,
                )
                await db.commit()
            except Exception as exc:  # noqa: BLE001
                return True, before, f"{after}; sync_modify warn: {exc}"[:180]
        return True, before, after


async def _process_batch(
    *,
    uids: list[int],
    apply: bool,
    shared_min: int,
    include_shared: bool,
    concurrency: int,
    timeout: float,
    exhaust_gap_mb: float,
    totals: Totals,
    plan_limit: int,
    verdict_limit: int,
) -> None:
    from app.core.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        rows, panels, shared = await _load_batch(db, uids)
        # coefficients for weighted live truth
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload

        from app.models.user import PanelAccount, User
        from app.services.orchestrator import account_coefficients_for_user

        coeff_by_acc: dict[int, float] = {}
        users_orm = list(
            (
                await db.execute(
                    select(User)
                    .where(User.id.in_(uids))
                    .options(selectinload(User.panel_accounts), selectinload(User.groups))
                )
            )
            .scalars()
            .all()
        )
        for u in users_orm:
            accs = [
                a
                for a in (u.panel_accounts or [])
                if a is not None
            ]
            try:
                m = await account_coefficients_for_user(db, u, accs)
            except Exception:  # noqa: BLE001
                m = {}
            for a in accs:
                try:
                    coeff_by_acc[int(a.id)] = float(m.get(int(a.id), 1.0) or 1.0)
                except Exception:  # noqa: BLE001
                    coeff_by_acc[int(a.id)] = 1.0
        await db.rollback()

    if not rows:
        return

    totals.users += len({r.user_id for r in rows})
    totals.accounts += len(rows)

    # Probe unique remotes once (skip meter-only placeholders)
    groups: dict[tuple[int, str], list[AccRow]] = {}
    for r in rows:
        if r.meter_only:
            continue
        groups.setdefault((r.panel_id, r.remote.lower()), []).append(r)
    totals.remotes_probed += len(groups)

    sem = asyncio.Semaphore(max(1, int(concurrency)))
    probe_cache: dict[tuple[int, str], ProbeHit] = {}

    async def _probe_key(key: tuple[int, str], sample: AccRow) -> None:
        owners = int(shared.get((key[0], key[1]), len(groups[key])))
        if not include_shared and owners >= int(shared_min):
            probe_cache[key] = ProbeHit("shared", None, 0, -1, None, f"owners={owners}")
            return
        panel = panels.get(sample.panel_id)
        if panel is None:
            probe_cache[key] = ProbeHit("", None, 0, -1, None, "panel missing")
            return
        async with sem:
            hit = await _probe_remote(panel, sample.remote, timeout)
        probe_cache[key] = hit

    await asyncio.gather(
        *[_probe_key(k, members[0]) for k, members in groups.items()]
    )

    # Per-user verdict
    by_user: dict[int, list[AccRow]] = {}
    for r in rows:
        by_user.setdefault(r.user_id, []).append(r)

    exhaust_gap = int(max(1.0, float(exhaust_gap_mb)) * 1024 * 1024)
    enable_keys: set[tuple[int, str]] = set()
    freeze_keys: set[tuple[int, str]] = set()
    exhaust_users: dict[int, dict[int, int]] = {}  # uid -> {account_id: live}

    for uid, urows in by_user.items():
        sample = urows[0]
        st = sample.user_status
        limit = int(sample.data_limit or 0)
        used = int(sample.used)

        # Per unique (panel, remote): pick best AccRow (highest local floor)
        best_by_key: dict[tuple[int, str], AccRow] = {}
        meter_only_rows: list[AccRow] = []
        for r in urows:
            if r.meter_only:
                meter_only_rows.append(r)
                continue
            key = (r.panel_id, r.remote.lower())
            floor = max(int(r.db_used or 0), int(r.last_remote_raw or 0))
            prev = best_by_key.get(key)
            if prev is None:
                best_by_key[key] = r
                continue
            prev_floor = max(int(prev.db_used or 0), int(prev.last_remote_raw or 0))
            if floor > prev_floor:
                best_by_key[key] = r

        live_raw = 0
        # projected_w ≈ what recount would yield after raising meters from live
        projected_w = 0
        unique_ok = 0
        unique_miss = 0
        unique_total = 0
        any_disabled = False
        any_enabled = False
        disabled_unique_keys: list[tuple[int, str]] = []
        enabled_unique_keys: list[tuple[int, str]] = []
        live_map: dict[int, int] = {}
        live_raised = False  # at least one unique remote live > local floor

        # Meter-only (NULL remote, real bytes) — always count toward B
        for r in meter_only_rows:
            coeff = max(0.01, float(coeff_by_acc.get(r.account_id, 1.0) or 1.0))
            local_floor = max(int(r.db_used or 0), int(r.last_remote_raw or 0))
            projected_w += int(round(local_floor * coeff))
            live_map[r.account_id] = local_floor

        for key, r in best_by_key.items():
            hit = probe_cache.get(key) or ProbeHit("", None, 0, -1, None, "no probe")
            owners = int(shared.get(key, 1))
            shared_row = (not include_shared) and owners >= int(shared_min)
            coeff = float(coeff_by_acc.get(r.account_id, 1.0) or 1.0)
            coeff = max(0.01, coeff)
            local_floor = max(int(r.db_used or 0), int(r.last_remote_raw or 0))

            if shared_row:
                # Never flip shared remotes; still count THIS user's stored meter
                # toward projected (same as recount) — do NOT trust full shared live.
                totals.skip_shared += 1
                projected_w += int(round(local_floor * coeff))
                if len(totals.plan) < plan_limit:
                    totals.plan.append(
                        PlanRow(
                            user=r.username,
                            user_id=r.user_id,
                            panel_id=r.panel_id,
                            panel=r.panel_name,
                            worker_id=r.worker_id,
                            remote=r.remote,
                            remote_status="shared",
                            live_used=None,
                            shared_owners=owners,
                            action="skip_shared",
                            error=f"owners={owners}",
                        )
                    )
                continue

            unique_total += 1

            if hit.error and hit.live_used < 0 and not hit.status:
                unique_miss += 1
                totals.miss += 1
                # Miss: keep local floor so we don't invent zeros; don't flip
                projected_w += int(round(local_floor * coeff))
                if len(totals.plan) < plan_limit:
                    totals.plan.append(
                        PlanRow(
                            user=r.username,
                            user_id=r.user_id,
                            panel_id=r.panel_id,
                            panel=r.panel_name,
                            worker_id=r.worker_id,
                            remote=r.remote,
                            remote_status=None,
                            live_used=None,
                            shared_owners=owners,
                            action="miss",
                            error=hit.error,
                        )
                    )
                continue

            disabled = _is_disabled_status(hit.status, hit.raw)
            if disabled:
                any_disabled = True
                disabled_unique_keys.append(key)
            else:
                any_enabled = True
                enabled_unique_keys.append(key)

            meter = local_floor
            if hit.live_used >= 0:
                unique_ok += 1
                live_raw += int(hit.live_used)
                if int(hit.live_used) > local_floor:
                    live_raised = True
                meter = max(local_floor, int(hit.live_used))
                # Raise every AccRow on this remote (apply path)
                for acc in urows:
                    if (acc.panel_id, acc.remote.lower()) == key:
                        live_map[acc.account_id] = max(
                            int(acc.db_used or 0),
                            int(acc.last_remote_raw or 0),
                            int(hit.live_used),
                        )
            projected_w += int(round(meter * coeff))

        astra_remaining = st in _ONLINE_USER and (
            limit <= 0 or used + exhaust_gap < limit
        )
        astra_cut = st in _CUT_USER or (limit > 0 and used >= limit)

        # B truth: after merging local high-water with unique live probes
        # (shared remotes contribute stored meters only), projected ≥ limit.
        # - live_raised: remotes prove Astra meters lagged (classic false-remaining)
        # - floors alone ≥ limit: stuck active / recount never flipped
        live_exhausted = bool(limit > 0 and projected_w >= limit)

        # Safe to ENABLE when volume is proven NOT finished.
        # One dead panel (miss) must NOT block enabling the rest — floors on
        # misses are already folded into projected_w.
        clearly_under = limit <= 0 or (
            projected_w + exhaust_gap < limit and used + exhaust_gap < limit
        )
        can_enable = bool(
            astra_remaining
            and clearly_under
            and unique_ok > 0
            and disabled_unique_keys
            and not live_exhausted
        )

        verdict_action = "ok"
        detail = ""

        # B first: really finished on panels, Astra still shows remaining
        if astra_remaining and live_exhausted:
            verdict_action = "exhaust_astra"
            totals.planned_exhaust += 1
            detail = (
                f"projected_w={_h(projected_w)} ≥ limit={_h(limit)} "
                f"astra used={_h(used)} status={st} "
                f"(unique_ok={unique_ok}/{unique_total} raised={live_raised})"
            )
            # Ensure apply path has meters even when only floors prove it
            if not live_map:
                for r in urows:
                    live_map[r.account_id] = max(
                        int(r.db_used or 0), int(r.last_remote_raw or 0)
                    )
            exhaust_users[uid] = live_map
            for k in enabled_unique_keys:
                freeze_keys.add(k)
        # C: Astra cut but remotes still on
        elif astra_cut and enabled_unique_keys:
            verdict_action = "freeze_remotes"
            totals.planned_freeze += 1
            detail = f"astra={st} used={_h(used)}/{_h(limit)} but remotes still enabled"
            for k in enabled_unique_keys:
                freeze_keys.add(k)
        # A: Astra remaining + remotes disabled + proven NOT exhausted
        elif can_enable:
            verdict_action = "enable_remotes"
            totals.planned_enable += 1
            detail = (
                f"astra remaining used={_h(used)}/{_h(limit)} "
                f"projected_w={_h(projected_w)} remotes disabled "
                f"(probed {unique_ok}/{unique_total})"
            )
            for k in disabled_unique_keys:
                enable_keys.add(k)
        elif astra_remaining and disabled_unique_keys and not can_enable:
            # Would have enabled under old logic — now skip for safety
            verdict_action = "ok"
            totals.already_ok += 1
            detail = (
                f"skip_enable_uncertain astra={st} used={_h(used)}/{_h(limit)} "
                f"projected_w={_h(projected_w)} miss={unique_miss}/{unique_total} "
                f"exhausted={live_exhausted}"
            )
        else:
            verdict_action = "ok"
            totals.already_ok += 1
            detail = (
                f"astra={st} used={_h(used)}/{_h(limit)} "
                f"projected_w={_h(projected_w)} unique_ok={unique_ok}/{unique_total} "
                f"dis={any_disabled} en={any_enabled}"
            )

        if len(totals.user_verdicts) < verdict_limit or verdict_action != "ok":
            if verdict_action != "ok" or len(totals.user_verdicts) < min(40, verdict_limit):
                totals.user_verdicts.append(
                    UserVerdict(
                        user_id=uid,
                        username=sample.username,
                        astra_status=st,
                        astra_used=used,
                        data_limit=limit,
                        live_raw_unique=live_raw,
                        live_weighted_unique=projected_w,
                        unique_probed=unique_ok,
                        unique_miss=unique_miss,
                        action=verdict_action,
                        detail=detail,
                    )
                )

    # Apply enable / freeze (unique remotes only)
    if apply and (enable_keys or freeze_keys or exhaust_users):
        # Exhaust Astra meters first (may flip status → limited)
        for uid, live_map in exhaust_users.items():
            ok, before, after = await _apply_exhaust(uid, live_map)
            if ok:
                totals.exhausted += 1
                if len(totals.plan) < plan_limit:
                    totals.plan.append(
                        PlanRow(
                            user=str(uid),
                            user_id=uid,
                            panel_id=0,
                            panel="—",
                            worker_id=None,
                            remote="*",
                            remote_status=None,
                            live_used=None,
                            shared_owners=1,
                            action="exhausted",
                            error=f"{before} → {after}",
                        )
                    )
            else:
                totals.failed += 1
                totals.errors.append({"user_id": uid, "error": after or before})

        async def _flip(key: tuple[int, str], disabled: bool) -> None:
            members = groups.get(key) or []
            if not members:
                return
            sample = members[0]
            panel = panels.get(sample.panel_id)
            if panel is None:
                return
            hit = probe_cache.get(key)
            nid = hit.numeric_id if hit else None
            async with sem:
                ok, err = await _set_disabled(
                    panel, sample.remote, nid, disabled=disabled, timeout=timeout
                )
            action = "frozen" if disabled else "enabled"
            if ok:
                if disabled:
                    totals.frozen += 1
                else:
                    totals.enabled += 1
            else:
                totals.failed += 1
                totals.errors.append(
                    {
                        "panel_id": sample.panel_id,
                        "remote": sample.remote,
                        "op": action,
                        "error": err,
                    }
                )
                action = "freeze_failed" if disabled else "enable_failed"
            if len(totals.plan) < plan_limit:
                for m in members[:3]:
                    totals.plan.append(
                        PlanRow(
                            user=m.username,
                            user_id=m.user_id,
                            panel_id=m.panel_id,
                            panel=m.panel_name,
                            worker_id=m.worker_id,
                            remote=m.remote,
                            remote_status=("disabled" if disabled else "active")
                            if ok
                            else (hit.status if hit else None),
                            live_used=hit.live_used if hit and hit.live_used >= 0 else None,
                            shared_owners=int(shared.get(key, 1)),
                            action=action,
                            error=None if ok else err,
                        )
                    )

        # Never enable and freeze the same key in one pass — freeze wins if both
        enable_keys -= freeze_keys
        await asyncio.gather(
            *[_flip(k, False) for k in enable_keys],
            *[_flip(k, True) for k in freeze_keys],
        )
    else:
        # dry-run plan rows for intended flips
        for k in enable_keys:
            members = groups.get(k) or []
            hit = probe_cache.get(k)
            for m in members[:2]:
                if len(totals.plan) >= plan_limit:
                    break
                totals.plan.append(
                    PlanRow(
                        user=m.username,
                        user_id=m.user_id,
                        panel_id=m.panel_id,
                        panel=m.panel_name,
                        worker_id=m.worker_id,
                        remote=m.remote,
                        remote_status=hit.status if hit else None,
                        live_used=hit.live_used if hit and hit.live_used >= 0 else None,
                        shared_owners=int(shared.get(k, 1)),
                        action="enable",
                    )
                )
        for k in freeze_keys:
            members = groups.get(k) or []
            hit = probe_cache.get(k)
            for m in members[:2]:
                if len(totals.plan) >= plan_limit:
                    break
                totals.plan.append(
                    PlanRow(
                        user=m.username,
                        user_id=m.user_id,
                        panel_id=m.panel_id,
                        panel=m.panel_name,
                        worker_id=m.worker_id,
                        remote=m.remote,
                        remote_status=hit.status if hit else None,
                        live_used=hit.live_used if hit and hit.live_used >= 0 else None,
                        shared_owners=int(shared.get(k, 1)),
                        action="freeze",
                    )
                )
        for uid in exhaust_users:
            if len(totals.plan) >= plan_limit:
                break
            totals.plan.append(
                PlanRow(
                    user=str(uid),
                    user_id=uid,
                    panel_id=0,
                    panel="—",
                    worker_id=None,
                    remote="*",
                    remote_status=None,
                    live_used=None,
                    shared_owners=1,
                    action="exhaust",
                )
            )


async def heal(
    *,
    apply: bool,
    usernames: list[str],
    user_ids: list[int],
    shared_min: int,
    include_shared: bool,
    limit_users: int,
    batch_size: int,
    concurrency: int,
    timeout: float,
    exhaust_gap_mb: float,
    plan_limit: int,
    verdict_limit: int,
    online_only: bool = False,
    cut_only: bool = False,
    remaining_first: bool = False,
) -> dict:
    from app.core.database import AsyncSessionLocal

    t0 = time.monotonic()
    totals = Totals()

    async with AsyncSessionLocal() as db:
        uids = await _candidate_user_ids(
            db,
            usernames=usernames,
            user_ids=user_ids,
            limit_users=limit_users,
            online_only=online_only,
            cut_only=cut_only,
            remaining_first=remaining_first,
        )
        await db.rollback()

    if not uids:
        return {
            "ok": True,
            "apply": apply,
            "candidate_users": 0,
            "dt": round(time.monotonic() - t0, 2),
            "plan": [],
            "user_verdicts": [],
        }

    bs = max(10, int(batch_size))
    for i in range(0, len(uids), bs):
        chunk = uids[i : i + bs]
        await _process_batch(
            uids=chunk,
            apply=apply,
            shared_min=shared_min,
            include_shared=include_shared,
            concurrency=concurrency,
            timeout=timeout,
            exhaust_gap_mb=exhaust_gap_mb,
            totals=totals,
            plan_limit=plan_limit,
            verdict_limit=verdict_limit,
        )
        print(
            f"[batch {i // bs + 1}/{(len(uids) + bs - 1) // bs}] "
            f"users={len(chunk)} "
            f"planA={totals.planned_enable} planB={totals.planned_exhaust} "
            f"planC={totals.planned_freeze} "
            f"enabled={totals.enabled} frozen={totals.frozen} "
            f"exhausted={totals.exhausted} ok={totals.already_ok} "
            f"miss={totals.miss} fail={totals.failed}",
            file=sys.stderr,
            flush=True,
        )

    # Compact verdicts: non-ok first
    totals.user_verdicts.sort(
        key=lambda v: (0 if v.action != "ok" else 1, v.username)
    )

    by_action: dict[str, int] = {}
    for v in totals.user_verdicts:
        by_action[v.action] = by_action.get(v.action, 0) + 1

    return {
        "ok": True,
        "apply": apply,
        "candidate_users": len(uids),
        "users_touched": totals.users,
        "accounts": totals.accounts,
        "remotes_probed": totals.remotes_probed,
        "enabled": totals.enabled,
        "frozen": totals.frozen,
        "exhausted": totals.exhausted,
        "planned_enable": totals.planned_enable,
        "planned_exhaust": totals.planned_exhaust,
        "planned_freeze": totals.planned_freeze,
        "already_ok": totals.already_ok,
        "verdict_counts": by_action,
        "skip_shared": totals.skip_shared,
        "miss": totals.miss,
        "failed": totals.failed,
        "errors": totals.errors[:50],
        "user_verdicts": [
            {
                "user": v.username,
                "user_id": v.user_id,
                "astra_status": v.astra_status,
                "astra_used": _h(v.astra_used),
                "limit": _h(v.data_limit),
                "live_raw_unique": _h(v.live_raw_unique),
                "live_weighted_unique": _h(v.live_weighted_unique),
                "unique_probed": v.unique_probed,
                "unique_miss": v.unique_miss,
                "action": v.action,
                "detail": v.detail,
            }
            for v in totals.user_verdicts[:verdict_limit]
        ],
        "plan": [
            {
                "user": p.user,
                "user_id": p.user_id,
                "panel_id": p.panel_id,
                "panel": p.panel,
                "worker_id": p.worker_id,
                "remote": p.remote,
                "remote_status": p.remote_status,
                "live_used": _h(p.live_used) if p.live_used is not None else None,
                "shared_owners": p.shared_owners,
                "action": p.action,
                "error": p.error,
            }
            for p in totals.plan[:plan_limit]
        ],
        "dt": round(time.monotonic() - t0, 2),
    }


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Two-way reconcile: false-disabled remotes AND false-remaining Astra quota"
    )
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--user", action="append", default=[])
    ap.add_argument("--user-id", action="append", type=int, default=[], dest="user_ids")
    ap.add_argument("--shared-min", type=int, default=8)
    ap.add_argument("--include-shared", action="store_true")
    ap.add_argument("--limit-users", type=int, default=8000)
    ap.add_argument("--batch-size", type=int, default=25)
    ap.add_argument("--concurrency", type=int, default=10)
    ap.add_argument("--timeout", type=float, default=8.0)
    ap.add_argument(
        "--exhaust-gap-mb",
        type=float,
        default=50.0,
        help="Astra still counts as «remaining» if used+gap < limit",
    )
    ap.add_argument(
        "--online-only",
        action="store_true",
        help="Only active/on_hold (hunt A false-disabled + B false-remaining)",
    )
    ap.add_argument(
        "--cut-only",
        action="store_true",
        help="Only limited/expired (hunt C remotes still enabled)",
    )
    ap.add_argument(
        "--remaining-first",
        action="store_true",
        help="Scan online-with-remaining users before already-cut ones",
    )
    ap.add_argument("--plan-limit", type=int, default=2500)
    ap.add_argument("--verdict-limit", type=int, default=1500)
    args = ap.parse_args()

    report = asyncio.run(
        heal(
            apply=bool(args.apply),
            usernames=list(args.user or []),
            user_ids=list(args.user_ids or []),
            shared_min=int(args.shared_min),
            include_shared=bool(args.include_shared),
            limit_users=int(args.limit_users),
            batch_size=int(args.batch_size),
            concurrency=int(args.concurrency),
            timeout=float(args.timeout),
            exhaust_gap_mb=float(args.exhaust_gap_mb),
            plan_limit=int(args.plan_limit),
            verdict_limit=int(args.verdict_limit),
            online_only=bool(args.online_only),
            cut_only=bool(args.cut_only),
            remaining_first=bool(args.remaining_first),
        )
    )
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
