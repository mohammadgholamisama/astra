"""Publish committed panel meters in bounded batches using the quota formula."""

import asyncio
from collections import defaultdict
import logging
import time

from sqlalchemy import select, text
from sqlalchemy.orm import load_only
from sqlalchemy.orm.attributes import set_committed_value

from app.core.database import AsyncSessionLocal
from app.models.group import GroupPanel, UserGroup
from app.models.user import PanelAccount, User, UserStatus

log = logging.getLogger(__name__)
_BATCH = 96
_BILLABLE = (UserStatus.active, UserStatus.on_hold, UserStatus.limited)


def install(connection):
    connection.exec_driver_sql("""
        CREATE TABLE IF NOT EXISTS astra_usage_publish_pending (
            user_id integer PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            revision bigserial NOT NULL,
            queued_at timestamptz NOT NULL DEFAULT clock_timestamp()
        )
    """)
    connection.exec_driver_sql("""
        CREATE INDEX IF NOT EXISTS ix_astra_publish_age
        ON astra_usage_publish_pending(queued_at,user_id)
    """)


async def _batch_coefficients(db, ids):
    from app.services.orchestrator import coefficient_from_config

    claims = defaultdict(dict)
    panel_max = defaultdict(dict)
    links = await db.execute(
        select(UserGroup.user_id, GroupPanel.panel_id, GroupPanel.group_id, GroupPanel.config)
        .join(GroupPanel, GroupPanel.group_id == UserGroup.group_id)
        .where(UserGroup.user_id.in_(ids))
    )
    for uid, pid, gid, config in links:
        coefficient = coefficient_from_config(config if isinstance(config, dict) else {})
        claims[uid][(pid, gid)] = coefficient
        maximum = panel_max[uid]
        maximum[pid] = max(maximum[pid], coefficient) if pid in maximum else coefficient
    return claims, panel_max


async def publish_batch():
    from app.services.orchestrator import (
        activate_on_hold_if_used, enforce_user_quota, recount_user_used_traffic,
    )

    changed = []
    blocked = []
    async with AsyncSessionLocal() as db:
        # Avoid getting in the way of a renewal or a simultaneous report.
        await db.execute(text("SET LOCAL lock_timeout='900ms'"))
        if not await db.scalar(text("SELECT pg_try_advisory_xact_lock(64022677)")):
            return 0, changed, blocked
        # Apply the batch limit after skipping locked users, so a busy head
        # of the queue cannot starve independent accounts.
        pending = dict((await db.execute(text("""
            SELECT q.user_id,q.revision FROM astra_usage_publish_pending q
            JOIN users u ON u.id=q.user_id
            ORDER BY q.queued_at,q.user_id LIMIT :lim
            FOR NO KEY UPDATE OF u SKIP LOCKED
        """), {"lim": _BATCH})).all())
        if not pending:
            return 0, changed, blocked
        users = (await db.scalars(
            select(User).where(User.id.in_(list(pending))).order_by(User.id)
        )).all()
        if not users:
            return 0, changed, blocked

        # The usage floor hook normally locks each user again. These rows are
        # already locked and their current values were read in this transaction.
        db.info["locked_usage_users"] = {user.id for user in users}
        now = int(time.time())
        active = [
            user for user in users
            if user.status in _BILLABLE and not (user.expire and 0 < user.expire <= now)
        ]
        if active:
            ids = [user.id for user in active]
            grouped = defaultdict(list)
            accounts = await db.scalars(
                select(PanelAccount).where(PanelAccount.user_id.in_(ids))
                .order_by(PanelAccount.id)
                .options(load_only(
                    PanelAccount.id, PanelAccount.user_id, PanelAccount.panel_id,
                    PanelAccount.group_id, PanelAccount.remote_id, PanelAccount.remote_username,
                    PanelAccount.status, PanelAccount.used_traffic, PanelAccount.applied_coefficient,
                    PanelAccount.coeff_anchor_raw, PanelAccount.coeff_anchor_weighted,
                    PanelAccount.created_at, PanelAccount.last_sync_at, PanelAccount.last_remote_raw,
                ))
            )
            for account in accounts:
                grouped[account.user_id].append(account)
            claims, panel_max = await _batch_coefficients(db, ids)
            for user in active:
                owned = grouped[user.id]
                set_committed_value(user, "panel_accounts", owned)
                coefficients = {
                    a.id: (
                        claims[user.id].get((a.panel_id, a.group_id), 1.0)
                        if a.group_id is not None else panel_max[user.id].get(a.panel_id, 1.0)
                    )
                    for a in owned
                }
                previous = user.status
                await recount_user_used_traffic(db, user, owned, account_coeffs=coefficients)
                await activate_on_hold_if_used(db, user)
                await enforce_user_quota(db, user, schedule_kill=False)
                if user.status != previous:
                    changed.append(user.id)
                    if user.status in (UserStatus.limited, UserStatus.expired):
                        blocked.append(user.id)
        await db.flush()
        # A newer meter received during the recount has a different revision.
        # In that case leave it pending for the next batch.
        await db.execute(text("""
            DELETE FROM astra_usage_publish_pending q
            USING unnest(CAST(:ids AS integer[]),CAST(:revisions AS bigint[])) p(user_id,revision)
            WHERE q.user_id=p.user_id AND q.revision=p.revision
        """), {"ids": [u.id for u in users], "revisions": [pending[u.id] for u in users]})
        await db.commit()
        return len(users), changed, blocked


async def _apply_status_changes(queue):
    from app.api.subscription import invalidate_user_feed_cache
    from app.services.orchestrator import kick_freeze_user

    while True:
        changed, blocked = await queue.get()
        try:
            await asyncio.to_thread(invalidate_user_feed_cache, *changed)
            for uid in blocked:
                try:
                    await kick_freeze_user(uid, remote_timeout=8.0, force=True)
                except Exception:
                    log.warning("Usage publisher freeze deferred user_id=%s", uid)
        except Exception:
            log.exception("Usage publisher status follow-up failed")


async def run():
    queue = asyncio.Queue()
    status_task = asyncio.create_task(_apply_status_changes(queue), name="usage-status-changes")
    try:
        while True:
            start = time.monotonic()
            try:
                count, changed, blocked = await publish_batch()
                if changed:
                    queue.put_nowait((changed, blocked))
                if count:
                    log.info("Usage published users=%s caps=%s dt=%.2fs",
                             count, len(blocked), time.monotonic()-start)
                await asyncio.sleep(.2 if count == _BATCH else 1)
            except Exception:
                log.exception("Usage publication failed; pending rows retained")
                await asyncio.sleep(1.5)
    finally:
        status_task.cancel()
        await asyncio.gather(status_task, return_exceptions=True)
