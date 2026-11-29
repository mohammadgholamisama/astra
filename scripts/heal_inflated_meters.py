# -*- coding: utf-8 -*-
"""Find + repair inflated panel_accounts meters (false «اتمام حجم»).

Typical failure: several users share the same remote_username on one panel
(e.g. ``sus``), or a remote was reset while Astra high-water kept the peak.
Stored ``users.used_traffic`` then stays ≫ live panel meters and users get
stuck ``limited``.

Safe rules:
  - Only shrink an account when a successful live get_usage returns and
    ``db_used - live >= --gap-mb`` (default 50MB).
  - Never invent zeros on timeout / 404 / circuit — leave those rows alone.
  - One live probe per (panel_id, remote) — shared remotes share one meter.
  - Force local adapter (clear worker_id) so a dead worker lease cannot stall.
  - After account fixes, recount with ``allow_shrink=True`` and enforce quota
    (reactivate when under limit).

Run on the live master:

  cd /opt/astra/backend && set -a && . /opt/astra/.env && set +a
  export PYTHONPATH=/opt/astra/backend
  .venv/bin/python /opt/astra/scripts/heal_inflated_meters.py --apply
  .venv/bin/python /opt/astra/scripts/heal_inflated_meters.py --user Fastt_user747_26 --apply

Dry-run (default) only prints the plan.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from dataclasses import asdict, dataclass
from pathlib import Path

_BACKEND = Path(__file__).resolve().parents[1] / "backend"
if _BACKEND.is_dir() and str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))


def _h(b: int) -> str:
    b = int(b or 0)
    if abs(b) >= 1024**3:
        return f"{b / 1024**3:.3f}GB"
    if abs(b) >= 1024**2:
        return f"{b / 1024**2:.2f}MB"
    if abs(b) >= 1024:
        return f"{b / 1024:.1f}KB"
    return f"{b}B"


@dataclass
class AccFix:
    account_id: int
    user_id: int
    username: str
    panel_id: int
    remote: str
    db_used: int
    live_used: int
    gap: int
    shared_owners: int
    ok: bool
    error: str = ""


@dataclass
class UserFix:
    user_id: int
    username: str
    before_used: int
    after_used: int
    data_limit: int
    before_status: str
    after_status: str
    accounts_shrunk: int
    reactivated: bool


@dataclass
class AccSnap:
    """Detached snapshot — never touch ORM after session closes."""

    account_id: int
    user_id: int
    username: str
    panel_id: int
    remote: str
    remote_id: str | None
    db_used: int
    panel: object  # detached Panel with attrs already loaded


def _prime_panel(panel) -> None:
    """Force-load every attr adapters / worker routing may read."""
    if panel is None:
        return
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
    worker = getattr(panel, "worker", None)
    if worker is not None:
        for key in ("id", "base_url", "api_token", "token", "is_active", "status"):
            getattr(worker, key, None)


async def _live_usage(panel, uname: str, rid: str | None, timeout: float) -> tuple[int | None, str]:
    from app.adapters.factory import get_adapter

    # Heal must not hang on a dead worker lease — always hit the panel locally.
    # (get_adapter routes via worker when panel.worker_id is set.)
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

    adapter = get_adapter(panel)
    try:
        try:
            res = await asyncio.wait_for(
                adapter.get_usage(  # type: ignore[call-arg]
                    uname, rid or uname, expand_links=False, bypass_cache=True
                ),
                timeout=timeout,
            )
        except TypeError:
            try:
                res = await asyncio.wait_for(
                    adapter.get_usage(  # type: ignore[call-arg]
                        uname, rid or uname, expand_links=False
                    ),
                    timeout=timeout,
                )
            except TypeError:
                res = await asyncio.wait_for(
                    adapter.get_usage(uname, rid or uname),
                    timeout=timeout,
                )
        if res is None or not getattr(res, "success", False):
            err = (getattr(res, "error", None) or "no result")[:160]
            return None, err
        return max(0, int(getattr(res, "used_traffic", 0) or 0)), ""
    except Exception as exc:  # noqa: BLE001
        return None, f"{type(exc).__name__}: {exc}"[:200]
    finally:
        close = getattr(adapter, "close", None)
        if callable(close):
            try:
                await close()
            except Exception:  # noqa: BLE001
                pass


async def _shared_owner_counts(
    db, panel_ids: list[int]
) -> dict[tuple[int, str], int]:
    """(panel_id, lower(remote)) → how many live rows share that remote."""
    from sqlalchemy import text

    if not panel_ids:
        return {}
    result = await db.execute(
        text(
            """
            SELECT panel_id, lower(trim(remote_username)) AS r, count(*)::int
            FROM panel_accounts
            WHERE panel_id = ANY(:pids)
              AND remote_username IS NOT NULL
              AND trim(remote_username) <> ''
              AND status IN ('active', 'error', 'pending')
            GROUP BY 1, 2
            HAVING count(*) > 1
            """
        ),
        {"pids": panel_ids},
    )
    return {(int(pid), str(r)): int(c) for pid, r, c in result.all()}


async def _candidate_account_ids(
    db,
    *,
    usernames: list[str],
    user_ids: list[int],
    min_db_mb: float,
    shared_min_owners: int,
    limited_only: bool,
    limit_accounts: int,
) -> list[int]:
    from sqlalchemy import text

    min_bytes = int(max(1.0, float(min_db_mb)) * 1024 * 1024)
    params: dict = {
        "min_bytes": min_bytes,
        "shared_min": max(2, int(shared_min_owners)),
        "lim": max(1, int(limit_accounts)),
    }
    filters = [
        "pa.status IN ('active', 'error', 'pending')",
        "coalesce(pa.remote_username, '') <> ''",
        "p.is_active IS TRUE",
        "p.type <> 'astra'",
        "pa.used_traffic >= :min_bytes",
    ]
    if usernames:
        filters.append("u.username = ANY(:names)")
        params["names"] = usernames
    if user_ids:
        filters.append("u.id = ANY(:uids)")
        params["uids"] = user_ids
    # Targeted user/id scan: every fat meter. Fleet scan: limited + prefer shared.
    targeted = bool(usernames or user_ids)
    if limited_only and not targeted:
        filters.append("u.status = 'limited'")

    sql = f"""
        WITH shared AS (
          SELECT panel_id, lower(trim(remote_username)) AS r, count(*)::int AS owners
          FROM panel_accounts
          WHERE remote_username IS NOT NULL AND trim(remote_username) <> ''
            AND status IN ('active', 'error', 'pending')
          GROUP BY 1, 2
          HAVING count(*) >= :shared_min
        )
        SELECT pa.id
        FROM panel_accounts pa
        JOIN users u ON u.id = pa.user_id
        JOIN panels p ON p.id = pa.panel_id
        LEFT JOIN shared s
          ON s.panel_id = pa.panel_id
         AND s.r = lower(trim(pa.remote_username))
        WHERE {' AND '.join(filters)}
          AND (
            CAST(:targeted AS boolean)
            OR s.owners IS NOT NULL
            OR u.status = 'limited'
          )
        ORDER BY
          CASE WHEN s.owners IS NOT NULL THEN 0 ELSE 1 END,
          coalesce(s.owners, 0) DESC,
          pa.used_traffic DESC
        LIMIT :lim
    """
    params["targeted"] = targeted
    rows = (await db.execute(text(sql), params)).all()
    return [int(r[0]) for r in rows]


async def heal(
    *,
    apply: bool,
    usernames: list[str],
    user_ids: list[int],
    gap_mb: float,
    min_db_mb: float,
    shared_min_owners: int,
    limited_only: bool,
    limit_accounts: int,
    concurrency: int,
    timeout: float,
) -> dict:
    from sqlalchemy import select
    from sqlalchemy.orm import selectinload

    from app.core.database import AsyncSessionLocal
    from app.models.user import PanelAccount, User, UserStatus
    from app.services.orchestrator import (
        enforce_user_quota,
        recount_user_used_traffic,
    )

    gap_bytes = int(max(1.0, float(gap_mb)) * 1024 * 1024)
    t0 = time.monotonic()

    async with AsyncSessionLocal() as db:
        aids = await _candidate_account_ids(
            db,
            usernames=usernames,
            user_ids=user_ids,
            min_db_mb=min_db_mb,
            shared_min_owners=shared_min_owners,
            limited_only=limited_only,
            limit_accounts=limit_accounts,
        )
        if not aids:
            return {
                "ok": True,
                "apply": apply,
                "candidates": 0,
                "account_fixes": [],
                "user_fixes": [],
                "dt": round(time.monotonic() - t0, 2),
            }

        from app.models.panel import Panel

        accounts = list(
            (
                await db.execute(
                    select(PanelAccount)
                    .where(PanelAccount.id.in_(aids))
                    .options(
                        selectinload(PanelAccount.panel).selectinload(Panel.worker),
                        selectinload(PanelAccount.user),
                    )
                )
            )
            .scalars()
            .all()
        )
        panel_ids = sorted({int(a.panel_id) for a in accounts if a.panel_id})
        shared = await _shared_owner_counts(db, panel_ids)

        snaps: list[AccSnap] = []
        seen_panels: dict[int, object] = {}
        for a in accounts:
            panel = a.panel
            if panel is not None:
                pid = int(panel.id)
                if pid in seen_panels:
                    panel = seen_panels[pid]
                else:
                    _prime_panel(panel)
                    w = getattr(panel, "worker", None)
                    if w is not None:
                        try:
                            db.expunge(w)
                        except Exception:  # noqa: BLE001
                            pass
                    try:
                        db.expunge(panel)
                    except Exception:  # noqa: BLE001
                        pass
                    seen_panels[pid] = panel
            snaps.append(
                AccSnap(
                    account_id=int(a.id),
                    user_id=int(a.user_id),
                    username=str(getattr(a.user, "username", "") or ""),
                    panel_id=int(a.panel_id),
                    remote=(a.remote_username or "").strip(),
                    remote_id=(a.remote_id or None),
                    db_used=int(a.used_traffic or 0),
                    panel=panel,
                )
            )
        await db.rollback()

    sem = asyncio.Semaphore(max(1, int(concurrency)))
    fixes: list[AccFix] = []

    # One live probe per (panel_id, remote) — shared remotes share the same
    # panel meter; probing hundreds of times trips worker/circuit and stalls.
    groups: dict[tuple[int, str], list[AccSnap]] = {}
    for s in snaps:
        key = (s.panel_id, s.remote.lower())
        groups.setdefault(key, []).append(s)

    async def _probe_group(
        key: tuple[int, str], members: list[AccSnap]
    ) -> list[AccFix]:
        sample = members[0]
        uname = sample.remote
        panel = sample.panel
        owners = shared.get(key, len(members))
        out: list[AccFix] = []

        def _base(snap: AccSnap) -> AccFix:
            return AccFix(
                account_id=snap.account_id,
                user_id=snap.user_id,
                username=snap.username,
                panel_id=snap.panel_id,
                remote=snap.remote,
                db_used=snap.db_used,
                live_used=-1,
                gap=0,
                shared_owners=int(owners),
                ok=False,
            )

        if panel is None or not getattr(panel, "is_active", True):
            for snap in members:
                b = _base(snap)
                b.error = "panel inactive/missing"
                out.append(b)
            return out
        ptype = getattr(getattr(panel, "type", None), "value", panel.type)
        if str(ptype) == "astra":
            for snap in members:
                b = _base(snap)
                b.error = "skip astra"
                out.append(b)
            return out

        # Prefer a remote_id when any member has one
        rid = next((m.remote_id for m in members if m.remote_id), None)
        async with sem:
            live, err = await _live_usage(panel, uname, rid, timeout=timeout)

        for snap in members:
            b = _base(snap)
            if live is None:
                b.error = err or "live miss"
                out.append(b)
                continue
            b.live_used = int(live)
            b.gap = max(0, snap.db_used - int(live))
            if b.gap < gap_bytes:
                b.error = "gap_below_threshold"
                b.ok = True
            else:
                b.ok = True
            out.append(b)
        return out

    group_results = await asyncio.gather(
        *[_probe_group(k, m) for k, m in groups.items()],
        return_exceptions=True,
    )
    for (key, members), r in zip(groups.items(), group_results):
        if isinstance(r, list):
            fixes.extend(r)
            continue
        err = f"{type(r).__name__}: {r}"[:200] if isinstance(r, Exception) else "probe fail"
        for snap in members:
            fixes.append(
                AccFix(
                    account_id=snap.account_id,
                    user_id=snap.user_id,
                    username=snap.username,
                    panel_id=snap.panel_id,
                    remote=snap.remote,
                    db_used=snap.db_used,
                    live_used=-1,
                    gap=0,
                    shared_owners=shared.get(key, 1),
                    ok=False,
                    error=err,
                )
            )

    shrinkable = [
        f
        for f in fixes
        if f.live_used >= 0 and f.gap >= gap_bytes and f.error == ""
    ]

    user_fixes: list[UserFix] = []
    if apply and shrinkable:
        by_user: dict[int, list[AccFix]] = {}
        for f in shrinkable:
            by_user.setdefault(int(f.user_id), []).append(f)

        for uid, aflist in by_user.items():
            async with AsyncSessionLocal() as db:
                user = await db.get(User, int(uid))
                if user is None:
                    continue
                before_used = int(user.used_traffic or 0)
                before_status = str(getattr(user.status, "value", user.status))
                accounts = list(
                    (
                        await db.execute(
                            select(PanelAccount).where(PanelAccount.user_id == int(uid))
                        )
                    )
                    .scalars()
                    .all()
                )
                by_id = {int(a.id): a for a in accounts}
                shrunk_n = 0
                for f in aflist:
                    acc = by_id.get(int(f.account_id))
                    if acc is None:
                        continue
                    live = max(0, int(f.live_used))
                    acc.used_traffic = live
                    if hasattr(acc, "last_remote_raw"):
                        acc.last_remote_raw = live
                    # Reset period anchors so weighted recount matches live raw.
                    if hasattr(acc, "coeff_anchor_raw"):
                        acc.coeff_anchor_raw = 0
                    if hasattr(acc, "coeff_anchor_weighted"):
                        acc.coeff_anchor_weighted = 0
                    shrunk_n += 1
                after = await recount_user_used_traffic(
                    db, user, accounts, allow_shrink=True
                )
                changed = await enforce_user_quota(db, user)
                reactivated = bool(
                    changed and user.status == UserStatus.active
                ) or (
                    before_status == "limited" and user.status == UserStatus.active
                )
                # Clear quota-frozen marks when active again
                if user.status == UserStatus.active:
                    from app.services.panel_usage_bulk import QUOTA_FROZEN_MARK

                    for acc in accounts:
                        if (acc.error_message or "") == QUOTA_FROZEN_MARK:
                            acc.error_message = None
                    try:
                        from app.services.worker_commands import clear_kill_cooldown

                        clear_kill_cooldown(int(uid))
                    except Exception:  # noqa: BLE001
                        pass
                await db.commit()
                # limited→active: remotes must leave PasarGuard disabled=true
                if reactivated or (
                    before_status == "limited"
                    and str(getattr(user.status, "value", user.status)) == "active"
                ):
                    try:
                        from app.services.orchestrator import sync_modify_user

                        await sync_modify_user(
                            db,
                            user,
                            skip_nginx_sync=True,
                            remote_timeout=12,
                        )
                        await db.commit()
                    except Exception:  # noqa: BLE001
                        pass
                user_fixes.append(
                    UserFix(
                        user_id=int(uid),
                        username=str(user.username or ""),
                        before_used=before_used,
                        after_used=int(after),
                        data_limit=int(user.data_limit or 0),
                        before_status=before_status,
                        after_status=str(getattr(user.status, "value", user.status)),
                        accounts_shrunk=shrunk_n,
                        reactivated=reactivated,
                    )
                )

    # Compact printable summary
    plan = [
        {
            "account_id": f.account_id,
            "user": f.username,
            "panel_id": f.panel_id,
            "remote": f.remote,
            "shared_owners": f.shared_owners,
            "db": _h(f.db_used),
            "live": _h(f.live_used) if f.live_used >= 0 else None,
            "gap": _h(f.gap),
            "action": (
                "shrink"
                if f.live_used >= 0 and f.gap >= gap_bytes and f.error == ""
                else ("ok" if f.error in ("", "gap_below_threshold") else "skip")
            ),
            "error": f.error or None,
        }
        for f in sorted(fixes, key=lambda x: -x.gap)
    ]
    users_out = [
        {
            "user_id": u.user_id,
            "username": u.username,
            "before": _h(u.before_used),
            "after": _h(u.after_used),
            "limit": _h(u.data_limit) if u.data_limit else "unlimited",
            "before_status": u.before_status,
            "after_status": u.after_status,
            "accounts_shrunk": u.accounts_shrunk,
            "reactivated": u.reactivated,
        }
        for u in user_fixes
    ]
    return {
        "ok": True,
        "apply": bool(apply),
        "candidates": len(aids),
        "probed": len(fixes),
        "shrinkable": len(shrinkable),
        "gap_mb": gap_mb,
        "account_plan": plan,
        "user_fixes": users_out,
        "dt": round(time.monotonic() - t0, 2),
    }


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Heal inflated panel meters / false limited users"
    )
    ap.add_argument(
        "--apply",
        action="store_true",
        help="Write shrinks + recount (default: dry-run)",
    )
    ap.add_argument("--user", action="append", default=[], help="Username (repeatable)")
    ap.add_argument("--user-id", action="append", type=int, default=[], dest="user_ids")
    ap.add_argument("--gap-mb", type=float, default=50.0, help="Min db-live gap to shrink")
    ap.add_argument(
        "--min-db-mb",
        type=float,
        default=100.0,
        help="Only probe accounts with used_traffic >= this",
    )
    ap.add_argument(
        "--shared-min",
        type=int,
        default=3,
        help="Prefer remotes shared by at least N accounts",
    )
    ap.add_argument(
        "--all-fat",
        action="store_true",
        help="Do not restrict to limited users when scanning fleet",
    )
    ap.add_argument("--limit", type=int, default=400, help="Max accounts to probe")
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--timeout", type=float, default=12.0)
    args = ap.parse_args()

    report = asyncio.run(
        heal(
            apply=bool(args.apply),
            usernames=list(args.user or []),
            user_ids=list(args.user_ids or []),
            gap_mb=float(args.gap_mb),
            min_db_mb=float(args.min_db_mb),
            shared_min_owners=int(args.shared_min),
            limited_only=not bool(args.all_fat),
            limit_accounts=int(args.limit),
            concurrency=int(args.concurrency),
            timeout=float(args.timeout),
        )
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    # non-zero if dry-run found shrinkable rows (handy for CI/alerts)
    if not report.get("apply") and int(report.get("shrinkable") or 0) > 0:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
