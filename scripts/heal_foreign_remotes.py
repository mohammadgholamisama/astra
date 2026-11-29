# -*- coding: utf-8 -*-
"""Unbind foreign / highly-shared remotes that contaminated Astra quota.

Bug: collision-adopt bound unrelated users to short remotes like ``sus``.
Those meters then billed every co-owner. This heal:

  1) Finds panel_accounts whose remote_username does NOT belong to the Astra user
     (not username / ``_gN`` / ``_pN`` alias), OR remotes with ≥ ``--shared-min``
     distinct owners.
  2) Clears remote_username / meters on those rows.
  3) Recounts with ``allow_shrink=True`` so inflated ``users.used_traffic`` drops.
  4) Optionally re-provisions cleared rows (``--reprovision``).

Dry-run by default. On the master:

  cd /opt/astra/backend && set -a && . /opt/astra/.env && set +a
  export PYTHONPATH=/opt/astra/backend
  .venv/bin/python /opt/astra/scripts/heal_foreign_remotes.py
  .venv/bin/python /opt/astra/scripts/heal_foreign_remotes.py --apply
  .venv/bin/python /opt/astra/scripts/heal_foreign_remotes.py --apply --reprovision
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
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


async def heal(
    *,
    apply: bool,
    shared_min: int,
    limit: int,
    user_ids: list[int],
    usernames: list[str],
    reprovision: bool,
) -> dict:
    from sqlalchemy import select, text
    from sqlalchemy.orm import selectinload

    from app.core.database import AsyncSessionLocal
    from app.models.user import PanelAccount, PanelAccountStatus, User
    from app.services.orchestrator import (
        enforce_user_quota,
        preferred_remote_username,
        provision_user_on_panels,
        recount_user_used_traffic,
        remote_belongs_to_astra_user,
    )

    t0 = time.monotonic()
    report: dict = {
        "apply": apply,
        "flagged_accounts": 0,
        "cleared": 0,
        "users_recounted": 0,
        "reprovisioned": 0,
        "samples": [],
        "errors": [],
    }

    async with AsyncSessionLocal() as db:
        # Distinct owners per (panel, remote)
        owner_rows = (
            await db.execute(
                text(
                    """
                    SELECT panel_id, lower(trim(remote_username)) AS r, count(DISTINCT user_id)::int
                    FROM panel_accounts
                    WHERE status IN ('active', 'error', 'pending')
                      AND remote_username IS NOT NULL AND trim(remote_username) <> ''
                    GROUP BY 1, 2
                    HAVING count(DISTINCT user_id) >= :sm
                    """
                ),
                {"sm": int(shared_min)},
            )
        ).all()
        shared_keys = {(int(p), str(r)) for p, r, _c in owner_rows}

        q = (
            select(PanelAccount)
            .where(
                PanelAccount.status.in_(
                    [
                        PanelAccountStatus.active,
                        PanelAccountStatus.error,
                        PanelAccountStatus.pending,
                    ]
                )
            )
            .options(selectinload(PanelAccount.user), selectinload(PanelAccount.panel))
        )
        if user_ids:
            q = q.where(PanelAccount.user_id.in_([int(x) for x in user_ids]))
        accounts = list((await db.execute(q)).scalars().all())
        if usernames:
            want = {u.strip().lower() for u in usernames if u.strip()}
            accounts = [
                a
                for a in accounts
                if a.user and (a.user.username or "").strip().lower() in want
            ]

        flagged: list[PanelAccount] = []
        for a in accounts:
            user = a.user
            if user is None:
                continue
            rem = (a.remote_username or "").strip()
            if not rem:
                continue
            key = (int(a.panel_id), rem.lower())
            foreign = not remote_belongs_to_astra_user(user.username, rem)
            shared = key in shared_keys
            if foreign or shared:
                flagged.append(a)
                if len(report["samples"]) < 40:
                    report["samples"].append(
                        {
                            "user": user.username,
                            "user_id": int(user.id),
                            "panel_id": int(a.panel_id),
                            "panel": getattr(a.panel, "name", None),
                            "remote": rem,
                            "used": _h(int(a.used_traffic or 0)),
                            "reason": "foreign" if foreign else "shared",
                        }
                    )
            if len(flagged) >= int(limit):
                break

        report["flagged_accounts"] = len(flagged)
        if not apply or not flagged:
            report["dt"] = round(time.monotonic() - t0, 2)
            return report

        touched_users: set[int] = set()
        for a in flagged:
            a.remote_username = None
            a.remote_id = None
            a.used_traffic = 0
            if hasattr(a, "last_remote_raw"):
                a.last_remote_raw = 0
            a.status = PanelAccountStatus.pending
            a.error_message = "ASTRA_FOREIGN_REMOTE_CLEARED"
            touched_users.add(int(a.user_id))
            report["cleared"] += 1

        await db.flush()

        for uid in sorted(touched_users):
            user = (
                await db.execute(
                    select(User)
                    .where(User.id == uid)
                    .options(selectinload(User.panel_accounts), selectinload(User.groups))
                )
            ).scalar_one_or_none()
            if user is None:
                continue
            try:
                await recount_user_used_traffic(
                    db, user, list(user.panel_accounts or []), allow_shrink=True
                )
                await enforce_user_quota(db, user)
                report["users_recounted"] += 1
            except Exception as exc:  # noqa: BLE001
                report["errors"].append({"user_id": uid, "error": str(exc)[:160]})

        await db.commit()

        if reprovision:
            for uid in sorted(touched_users):
                try:
                    async with AsyncSessionLocal() as db2:
                        user = (
                            await db2.execute(
                                select(User)
                                .where(User.id == uid)
                                .options(
                                    selectinload(User.panel_accounts),
                                    selectinload(User.groups),
                                )
                            )
                        ).scalar_one_or_none()
                        if user is None:
                            continue
                        # preferred_remote_username drops foreign leftovers
                        for acc in user.panel_accounts or []:
                            if (acc.error_message or "") == "ASTRA_FOREIGN_REMOTE_CLEARED":
                                _ = preferred_remote_username(
                                    user,
                                    acc,
                                    shared_panel=False,
                                    group_id=getattr(acc, "group_id", None),
                                )
                        await provision_user_on_panels(db2, user)
                        await db2.commit()
                        report["reprovisioned"] += 1
                except Exception as exc:  # noqa: BLE001
                    report["errors"].append(
                        {"user_id": uid, "reprovision": str(exc)[:160]}
                    )

    report["dt"] = round(time.monotonic() - t0, 2)
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description="Heal foreign/shared remote contamination")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--reprovision", action="store_true")
    ap.add_argument("--shared-min", type=int, default=3)
    ap.add_argument("--limit", type=int, default=20000)
    ap.add_argument("--user-id", action="append", type=int, default=[], dest="user_ids")
    ap.add_argument("--user", action="append", default=[])
    args = ap.parse_args()
    out = asyncio.run(
        heal(
            apply=bool(args.apply),
            shared_min=int(args.shared_min),
            limit=int(args.limit),
            user_ids=list(args.user_ids or []),
            usernames=list(args.user or []),
            reprovision=bool(args.reprovision),
        )
    )
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
