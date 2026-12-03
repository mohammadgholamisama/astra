# -*- coding: utf-8 -*-
"""Heal «reset ghost» meters: remote reset to ~0 but Astra kept the old peak.

Root cause (fixed in 1.9.616): orchestrator refresh used
``max(prev, got)`` when ``got == 0``, so a successful Pasarguard/Marzban
reset looked like a no-op on the sub. Victims still show pre-reset volume.

This tester:
  1) Pulls live ``GET /api/users`` per panel (force local — ignore worker lease)
  2) Finds accounts where ``db_used - live >= gap`` (exact remote match)
  3) Flags ``reset_ghost`` when live is 0 / tiny while db is fat
  4) With ``--apply``: snaps account meters to live, recounts with
     ``allow_shrink=True``, re-enforces quota (limited→active when under)

Safe rules:
  - Never invent zeros on failed / empty panel pulls
  - Skip shared remotes (owners ≥ ``--shared-min``) — one meter must not
    wipe every co-mapped Astra user
  - Skip Astra-node panels
  - Dry-run is default

Run on the live master:

  cd /opt/astra/backend && set -a && . /opt/astra/.env && set +a
  export PYTHONPATH=/opt/astra/backend
  .venv/bin/python /opt/astra/scripts/heal_post_reset_meters.py
  .venv/bin/python /opt/astra/scripts/heal_post_reset_meters.py --apply
  .venv/bin/python /opt/astra/scripts/heal_post_reset_meters.py --user Fastt_user763_4 --apply
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from dataclasses import dataclass
from pathlib import Path

_BACKEND = Path(__file__).resolve().parents[1] / "backend"
if _BACKEND.is_dir() and str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))


def _h(b: int) -> str:
    b = int(b or 0)
    sign = "-" if b < 0 else ""
    b = abs(b)
    if b >= 1024**3:
        return f"{sign}{b / 1024**3:.3f}GB"
    if b >= 1024**2:
        return f"{sign}{b / 1024**2:.2f}MB"
    if b >= 1024:
        return f"{sign}{b / 1024:.1f}KB"
    return f"{sign}{b}B"


@dataclass
class AccPlan:
    account_id: int
    user_id: int
    username: str
    panel_id: int
    panel_name: str
    remote: str
    db_used: int
    live_used: int
    gap: int
    shared_owners: int
    kind: str  # reset_ghost | shrink | ok | skip
    error: str = ""


def _force_local_panel(panel) -> None:
    """Heal must not hang on a dead worker lease."""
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


async def _shared_owner_counts(
    db, panel_ids: list[int]
) -> dict[tuple[int, str], int]:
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


def _lookup_live(usage_map: dict[str, int], remote: str) -> int | None:
    """Exact / case-insensitive remote → live bytes. None if missing."""
    rem = (remote or "").strip()
    if not rem or not usage_map:
        return None
    if rem in usage_map:
        return max(0, int(usage_map[rem]))
    low = rem.lower()
    if low in usage_map:
        return max(0, int(usage_map[low]))
    # build lower index lazily via scan (maps are per-panel, usually <50k)
    for k, v in usage_map.items():
        if str(k).strip().lower() == low:
            return max(0, int(v or 0))
    return None


async def heal(
    *,
    apply: bool,
    usernames: list[str],
    user_ids: list[int],
    gap_mb: float,
    ghost_live_mb: float,
    min_db_mb: float,
    shared_min: int,
    panel_ids: list[int],
    concurrency: int,
    only_ghosts: bool,
) -> dict:
    from sqlalchemy import select

    from app.core.database import AsyncSessionLocal
    from app.models.panel import Panel
    from app.models.user import PanelAccount, PanelAccountStatus, User, UserStatus
    from app.services.orchestrator import (
        enforce_user_quota,
        recount_user_used_traffic,
        sync_modify_user,
    )
    from app.services.panel_usage_bulk import (
        QUOTA_FROZEN_MARK,
        _BULK_TYPES,
        fetch_panel_usage_map,
    )

    gap_bytes = int(max(0.5, float(gap_mb)) * 1024 * 1024)
    ghost_live_bytes = int(max(0.0, float(ghost_live_mb)) * 1024 * 1024)
    min_db_bytes = int(max(0.0, float(min_db_mb)) * 1024 * 1024)
    shared_floor = max(2, int(shared_min))
    t0 = time.monotonic()

    async with AsyncSessionLocal() as db:
        pq = select(Panel).where(
            Panel.is_active.is_(True),
            Panel.type.in_(tuple(_BULK_TYPES)),
        )
        if panel_ids:
            pq = pq.where(Panel.id.in_([int(x) for x in panel_ids]))
        panels = list((await db.execute(pq.order_by(Panel.id))).scalars().all())
        for p in panels:
            _prime_panel(p)
            try:
                db.expunge(p)
            except Exception:  # noqa: BLE001
                pass

        aq = (
            select(PanelAccount, User.username, Panel.name)
            .join(User, User.id == PanelAccount.user_id)
            .join(Panel, Panel.id == PanelAccount.panel_id)
            .where(
                PanelAccount.status.in_(
                    (
                        PanelAccountStatus.active,
                        PanelAccountStatus.error,
                        PanelAccountStatus.pending,
                    )
                ),
                Panel.is_active.is_(True),
                Panel.type.in_(tuple(_BULK_TYPES)),
                PanelAccount.used_traffic >= min_db_bytes,
                PanelAccount.remote_username.isnot(None),
                PanelAccount.remote_username != "",
            )
        )
        if usernames:
            aq = aq.where(User.username.in_(list(usernames)))
        if user_ids:
            aq = aq.where(User.id.in_([int(x) for x in user_ids]))
        if panel_ids:
            aq = aq.where(PanelAccount.panel_id.in_([int(x) for x in panel_ids]))
        raw_rows = (await db.execute(aq)).all()
        # Detach into plain tuples — never touch ORM after session closes.
        rows = [
            (
                int(a.id),
                int(a.user_id),
                int(a.panel_id),
                (a.remote_username or "").strip(),
                int(a.used_traffic or 0),
                str(uname or ""),
                str(pname or ""),
            )
            for a, uname, pname in raw_rows
        ]
        panel_id_set = sorted({pid for _, _, pid, _, _, _, _ in rows})
        shared = await _shared_owner_counts(db, panel_id_set)
        await db.rollback()

    # Keep only panels that have fat candidates (or explicit --panel)
    want_pids = set(panel_id_set)
    if panel_ids and not rows and not usernames and not user_ids:
        want_pids = {int(x) for x in panel_ids}
    panels = [p for p in panels if int(p.id) in want_pids] if want_pids else panels

    sem = asyncio.Semaphore(max(1, int(concurrency)))
    usage_by_panel: dict[int, dict[str, int]] = {}
    panel_errors: dict[int, str] = {}

    async def _pull(panel: Panel) -> None:
        pid = int(panel.id)
        _force_local_panel(panel)
        async with sem:
            try:
                umap = await fetch_panel_usage_map(panel)
            except Exception as exc:  # noqa: BLE001
                panel_errors[pid] = f"{type(exc).__name__}: {exc}"[:200]
                usage_by_panel[pid] = {}
                return
        if not umap:
            panel_errors[pid] = "empty_usage_map"
            usage_by_panel[pid] = {}
            return
        # lower-case aliases for lookup (keep original keys too)
        merged = {str(k): int(v or 0) for k, v in umap.items() if str(k).strip()}
        for k, v in list(merged.items()):
            low = k.lower()
            if low not in merged:
                merged[low] = int(v)
        usage_by_panel[pid] = merged

    if panels:
        await asyncio.gather(*[_pull(p) for p in panels])

    panel_name = {int(p.id): str(p.name or p.id) for p in panels}
    plans: list[AccPlan] = []
    for aid, uid, pid, rem, db_used, uname, pname in rows:
        owners = int(shared.get((pid, rem.lower()), 1))
        base = AccPlan(
            account_id=int(aid),
            user_id=int(uid),
            username=str(uname or ""),
            panel_id=int(pid),
            panel_name=str(pname or panel_name.get(pid, pid)),
            remote=rem,
            db_used=int(db_used),
            live_used=-1,
            gap=0,
            shared_owners=owners,
            kind="skip",
        )
        if owners >= shared_floor:
            base.error = f"shared_remote owners={owners}"
            plans.append(base)
            continue
        umap = usage_by_panel.get(pid)
        if umap is None:
            base.error = panel_errors.get(pid) or "panel_not_pulled"
            plans.append(base)
            continue
        if not umap:
            base.error = panel_errors.get(pid) or "empty_usage_map"
            plans.append(base)
            continue
        live = _lookup_live(umap, rem)
        if live is None:
            base.error = "remote_not_in_live_map"
            plans.append(base)
            continue
        base.live_used = int(live)
        base.gap = max(0, db_used - int(live))
        if base.gap < gap_bytes:
            base.kind = "ok"
            base.error = "gap_below_threshold"
            plans.append(base)
            continue
        # Classic post-reset: live ~0, db still fat
        if int(live) <= ghost_live_bytes:
            base.kind = "reset_ghost"
        else:
            base.kind = "shrink"
        if only_ghosts and base.kind != "reset_ghost":
            base.kind = "ok"
            base.error = "not_ghost"
            plans.append(base)
            continue
        plans.append(base)

    actionable = [p for p in plans if p.kind in ("reset_ghost", "shrink")]

    user_fixes: list[dict] = []
    if apply and actionable:
        by_user: dict[int, list[AccPlan]] = {}
        for p in actionable:
            by_user.setdefault(int(p.user_id), []).append(p)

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
                            select(PanelAccount).where(
                                PanelAccount.user_id == int(uid)
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                by_id = {int(a.id): a for a in accounts}
                shrunk_n = 0
                ghost_n = 0
                for plan in aflist:
                    acc = by_id.get(int(plan.account_id))
                    if acc is None:
                        continue
                    live = max(0, int(plan.live_used))
                    acc.used_traffic = live
                    if hasattr(acc, "last_remote_raw"):
                        acc.last_remote_raw = live
                    if hasattr(acc, "coeff_anchor_raw"):
                        acc.coeff_anchor_raw = 0
                    if hasattr(acc, "coeff_anchor_weighted"):
                        acc.coeff_anchor_weighted = 0
                    # Stamp sync so stale worker cache cannot revive the peak.
                    from datetime import datetime, timezone

                    acc.last_sync_at = datetime.now(timezone.utc)
                    shrunk_n += 1
                    if plan.kind == "reset_ghost":
                        ghost_n += 1
                after = await recount_user_used_traffic(
                    db, user, accounts, allow_shrink=True
                )
                changed = await enforce_user_quota(db, user)
                reactivated = bool(
                    changed and user.status == UserStatus.active
                ) or (
                    before_status == "limited"
                    and user.status == UserStatus.active
                )
                if user.status == UserStatus.active:
                    for acc in accounts:
                        if (acc.error_message or "") == QUOTA_FROZEN_MARK:
                            acc.error_message = None
                    try:
                        from app.services.worker_commands import clear_kill_cooldown

                        clear_kill_cooldown(int(uid))
                    except Exception:  # noqa: BLE001
                        pass
                await db.commit()
                if reactivated or (
                    before_status == "limited"
                    and str(getattr(user.status, "value", user.status))
                    == "active"
                ):
                    try:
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
                    {
                        "user_id": int(uid),
                        "username": str(user.username or ""),
                        "before": _h(before_used),
                        "after": _h(int(after)),
                        "limit": _h(int(user.data_limit or 0))
                        if int(user.data_limit or 0)
                        else "unlimited",
                        "before_status": before_status,
                        "after_status": str(
                            getattr(user.status, "value", user.status)
                        ),
                        "accounts_shrunk": shrunk_n,
                        "reset_ghosts": ghost_n,
                        "reactivated": reactivated,
                    }
                )

    ghosts = [p for p in actionable if p.kind == "reset_ghost"]
    shrinks = [p for p in actionable if p.kind == "shrink"]
    plan_out = [
        {
            "account_id": p.account_id,
            "user": p.username,
            "panel": f"{p.panel_id}:{p.panel_name}",
            "remote": p.remote,
            "shared_owners": p.shared_owners,
            "db": _h(p.db_used),
            "live": _h(p.live_used) if p.live_used >= 0 else None,
            "gap": _h(p.gap),
            "kind": p.kind,
            "error": p.error or None,
        }
        for p in sorted(plans, key=lambda x: (-(1 if x.kind == "reset_ghost" else 0), -x.gap))
        if p.kind in ("reset_ghost", "shrink")
        or (p.error and p.error not in ("gap_below_threshold", "not_ghost"))
    ]
    # Keep report readable — actionable first, then first 40 skips with errors
    actionable_out = [x for x in plan_out if x["kind"] in ("reset_ghost", "shrink")]
    skip_out = [x for x in plan_out if x["kind"] == "skip"][:40]

    return {
        "ok": True,
        "apply": bool(apply),
        "panels_pulled": len(usage_by_panel),
        "panel_errors": panel_errors,
        "candidates": len(rows),
        "reset_ghosts": len(ghosts),
        "other_shrinks": len(shrinks),
        "actionable": len(actionable),
        "gap_mb": gap_mb,
        "ghost_live_mb": ghost_live_mb,
        "account_plan": actionable_out + skip_out,
        "user_fixes": user_fixes,
        "dt": round(time.monotonic() - t0, 2),
    }


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Heal post-reset ghost meters (remote 0, Astra still fat)"
    )
    ap.add_argument(
        "--apply",
        action="store_true",
        help="Write shrinks + recount (default: dry-run)",
    )
    ap.add_argument("--user", action="append", default=[], help="Username (repeatable)")
    ap.add_argument(
        "--user-id", action="append", type=int, default=[], dest="user_ids"
    )
    ap.add_argument(
        "--panel", action="append", type=int, default=[], dest="panel_ids"
    )
    ap.add_argument(
        "--gap-mb",
        type=float,
        default=10.0,
        help="Min db-live gap (MB) to shrink",
    )
    ap.add_argument(
        "--ghost-live-mb",
        type=float,
        default=5.0,
        help="Live ≤ this (MB) + fat db ⇒ reset_ghost",
    )
    ap.add_argument(
        "--min-db-mb",
        type=float,
        default=20.0,
        help="Only scan accounts with used_traffic ≥ this (MB)",
    )
    ap.add_argument(
        "--shared-min",
        type=int,
        default=3,
        help="Skip remotes shared by ≥ N live accounts",
    )
    ap.add_argument(
        "--only-ghosts",
        action="store_true",
        help="Only fix reset_ghost rows (live≈0), skip other shrinks",
    )
    ap.add_argument("--concurrency", type=int, default=4, help="Parallel panel pulls")
    args = ap.parse_args()

    report = asyncio.run(
        heal(
            apply=bool(args.apply),
            usernames=list(args.user or []),
            user_ids=list(args.user_ids or []),
            gap_mb=float(args.gap_mb),
            ghost_live_mb=float(args.ghost_live_mb),
            min_db_mb=float(args.min_db_mb),
            shared_min=int(args.shared_min),
            panel_ids=list(args.panel_ids or []),
            concurrency=int(args.concurrency),
            only_ghosts=bool(args.only_ghosts),
        )
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if not report.get("apply") and int(report.get("actionable") or 0) > 0:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
