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
        params: dict = {"lim": int(limit), "sm": int(shared_min)}
        filters = [
            "pa.status IN ('active', 'error', 'pending')",
            "pa.remote_username IS NOT NULL AND trim(pa.remote_username) <> ''",
        ]
        if user_ids:
            filters.append("pa.user_id = ANY(:uids)")
            params["uids"] = [int(x) for x in user_ids]
        if usernames:
            filters.append("lower(u.username) = ANY(:unames)")
            params["unames"] = [str(x).strip().lower() for x in usernames]

        # Lightweight candidate rows — no selectinload of the whole fleet.
        rows = (
            await db.execute(
                text(
                    f"""
                    WITH shared AS (
                      SELECT panel_id, lower(trim(remote_username)) AS r,
                             count(DISTINCT user_id)::int AS owners
                      FROM panel_accounts
                      WHERE status IN ('active', 'error', 'pending')
                        AND remote_username IS NOT NULL AND trim(remote_username) <> ''
                      GROUP BY 1, 2
                      HAVING count(DISTINCT user_id) >= :sm
                    )
                    SELECT pa.id AS account_id, pa.user_id, u.username,
                           pa.panel_id, p.name AS panel_name,
                           pa.remote_username, pa.used_traffic,
                           COALESCE(s.owners, 1) AS owners
                    FROM panel_accounts pa
                    JOIN users u ON u.id = pa.user_id
                    JOIN panels p ON p.id = pa.panel_id
                    LEFT JOIN shared s
                      ON s.panel_id = pa.panel_id
                     AND s.r = lower(trim(pa.remote_username))
                    WHERE {' AND '.join(filters)}
                    ORDER BY pa.used_traffic DESC NULLS LAST, pa.id
                    LIMIT :lim
                    """
                ),
                params,
            )
        ).mappings().all()
        await db.rollback()

    flagged: list[dict] = []
    for r in rows:
        rem = (r["remote_username"] or "").strip()
        uname = (r["username"] or "").strip()
        foreign = not remote_belongs_to_astra_user(uname, rem)
        shared = int(r["owners"] or 1) >= int(shared_min)
        if not (foreign or shared):
            continue
        flagged.append(
            {
                "account_id": int(r["account_id"]),
                "user_id": int(r["user_id"]),
                "username": uname,
                "panel_id": int(r["panel_id"]),
                "panel": r["panel_name"],
                "remote": rem,
                "used": int(r["used_traffic"] or 0),
                "owners": int(r["owners"] or 1),
                "reason": "foreign" if foreign else "shared",
            }
        )

    report["flagged_accounts"] = len(flagged)
    report["samples"] = [
        {
            "user": x["username"],
            "user_id": x["user_id"],
            "panel_id": x["panel_id"],
            "panel": x["panel"],
            "remote": x["remote"],
            "used": _h(x["used"]),
            "owners": x["owners"],
            "reason": x["reason"],
        }
        for x in flagged[:40]
    ]

    if not apply or not flagged:
        report["dt"] = round(time.monotonic() - t0, 2)
        return report

    account_ids = [x["account_id"] for x in flagged]
    touched_users = sorted({x["user_id"] for x in flagged})

    async with AsyncSessionLocal() as db:
        accs = list(
            (
                await db.execute(
                    select(PanelAccount).where(PanelAccount.id.in_(account_ids))
                )
            )
            .scalars()
            .all()
        )
        for a in accs:
            a.remote_username = None
            a.remote_id = None
            a.used_traffic = 0
            if hasattr(a, "last_remote_raw"):
                a.last_remote_raw = 0
            a.status = PanelAccountStatus.pending
            a.error_message = "ASTRA_FOREIGN_REMOTE_CLEARED"
            report["cleared"] += 1
        await db.flush()

        for uid in touched_users:
            user = (
                await db.execute(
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
        from app.models.group import UserGroup
        from app.services.orchestrator import resolve_panels_for_groups

        for uid in touched_users:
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
                    for acc in user.panel_accounts or []:
                        if (acc.error_message or "") == "ASTRA_FOREIGN_REMOTE_CLEARED":
                            _ = preferred_remote_username(
                                user,
                                acc,
                                shared_panel=False,
                                group_id=getattr(acc, "group_id", None),
                            )
                    gids = [
                        int(r[0])
                        for r in (
                            await db2.execute(
                                select(UserGroup.group_id).where(
                                    UserGroup.user_id == uid
                                )
                            )
                        ).all()
                    ]
                    targets = (
                        await resolve_panels_for_groups(db2, gids) if gids else []
                    )
                    if targets:
                        await provision_user_on_panels(db2, user, targets)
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
