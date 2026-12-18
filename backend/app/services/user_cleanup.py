"""Drain committed user deletions from the background role, without holding DB I/O open."""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import asynccontextmanager

from sqlalchemy import delete, func, select, update

from app.core.database import session_scope
from app.models.panel import Panel, PanelType
from app.models.user import GroupRemoteCut, PanelAccount, PanelAccountStatus, PanelRemoval, UsernameClaim, User
from app.services import orchestrator

logger = logging.getLogger(__name__)


# Cleanup must advance even when bulk usage holds the single background
# semaphore across slow I/O. Share the existing engine, with at most one
# cleanup transaction per event loop and no semaphore held during panel RPC.
_cleanup_loop_owner = None
_cleanup_db_slot = None


@asynccontextmanager
async def cleanup_session():
    global _cleanup_loop_owner, _cleanup_db_slot
    loop = asyncio.get_running_loop()
    if _cleanup_loop_owner is not loop:
        _cleanup_loop_owner = loop
        _cleanup_db_slot = asyncio.Semaphore(1)
    async with _cleanup_db_slot:
        async with session_scope() as db:
            yield db


async def drain_one(semaphore: asyncio.Semaphore | None = None) -> bool:
    now = int(time.time())
    async with cleanup_session() as db:
        row = await db.scalar(
            select(UsernameClaim).where(UsernameClaim.due <= now)
            .order_by(UsernameClaim.due, UsernameClaim.name).limit(1)
        )
        if row is None:
            return False
        key, jobs = row.name, list(row.jobs or [])
        # Atomic claim also on SQLite. Recover after process death or cancellation.
        lease = now + 360
        claimed = await db.execute(
            update(UsernameClaim).where(
                UsernameClaim.name == key, UsernameClaim.due == row.due
            ).values(due=lease)
        )
        if not claimed.rowcount:
            return False
        if await db.scalar(select(User.id).where(func.lower(User.username) == key)):
            return True
        ids = {j["panel_id"] for j in jobs}
        panels = {
            p.id: orchestrator._freeze_panel_for_bg(p)
            for p in await db.scalars(select(Panel).where(Panel.id.in_(ids)))
        }
        names = {(j.get("remote_username") or j["astra_username"]).lower() for j in jobs}
        owners = set((await db.execute(
            select(PanelAccount.panel_id, func.lower(PanelAccount.remote_username))
            .where(PanelAccount.panel_id.in_(ids),
                   func.lower(PanelAccount.remote_username).in_(names))
        )).all())
    work = []
    for job in jobs:
        name = job.get("remote_username") or job["astra_username"]
        pid = job["panel_id"]
        if (pid, name.lower()) in owners or not orchestrator.remote_belongs_to_astra_user(
            job["astra_username"], name
        ):
            continue
        if pid in panels:
            work.append(dict(job, panel=panels[pid]))
    try:
        await asyncio.wait_for(orchestrator.purge_user_remotes_background(work, semaphore=semaphore), 300)
    except asyncio.TimeoutError:
        logger.warning("user remote cleanup wave timed out; preserving confirmed results")
    done = {(j["panel_id"], j.get("remote_username"), j.get("remote_id"))
            for j in work if j.get("confirmed")}
    remaining = [j for j in jobs if
                 (j["panel_id"], j.get("remote_username"), j.get("remote_id")) not in done]
    async with cleanup_session() as db:
        row = await db.get(UsernameClaim, key, with_for_update=True)
        if row is not None and row.due == lease:
            if remaining:
                row.jobs = remaining
                row.due = int(time.time()) + 120
                logger.warning("remote cleanup pending panels=%s", len(remaining))
            else:
                await db.delete(row)
    return True


async def _user_loop(semaphore: asyncio.Semaphore) -> None:
    while True:
        try:
            if await drain_one(semaphore):
                continue
        except Exception:
            logger.exception("remote cleanup deferred")
        await asyncio.sleep(2)


async def _cut_one(job: GroupRemoteCut) -> bool:
    """Only retire the original identity. A revived account cancels old work."""
    from app.models.group import GroupPanel

    async def current(db):
        acc = await db.get(PanelAccount, job.account_id, with_for_update=True)
        if (not acc or acc.status != PanelAccountStatus.deleted
                or acc.group_id not in (None, job.group_id)
                or (acc.user_id, acc.panel_id, acc.remote_username or "", acc.remote_id)
                != (job.user_id, job.panel_id, job.name, job.remote_id)):
            return None
        if await db.scalar(select(GroupPanel.id).where(
            GroupPanel.group_id == job.group_id, GroupPanel.panel_id == job.panel_id
        )):
            # Reattached panels keep their remote. A full group delete drops
            # memberships first, then the group in a separate transaction.
            from app.models.group import UserGroup
            if await db.scalar(select(UserGroup.id).where(
                UserGroup.group_id == job.group_id, UserGroup.user_id == job.user_id
            )):
                return None
            raise RuntimeError("group still attached")
        # Protect shared identities, including case variants and aliases on another user.
        same = func.lower(PanelAccount.remote_username) == job.name.lower()
        if job.remote_id:
            same = same | (PanelAccount.remote_id == job.remote_id)
        if await db.scalar(select(PanelAccount.id).where(
            PanelAccount.panel_id == job.panel_id,
            PanelAccount.status != PanelAccountStatus.deleted, same
        ).limit(1)):
            return None
        return acc

    async with cleanup_session() as db:
        if await current(db) is None:
            return True
        owner = await db.scalar(select(User.username).where(User.id == job.user_id))
        panel = await db.get(Panel, job.panel_id)
        if not panel or panel.base_url != job.endpoint or not owner:
            return False
        if not job.name or not orchestrator.owned_remote_or_none(owner, job.name):
            return False
        frozen = orchestrator._freeze_panel_for_bg(panel)

    rid = job.remote_id
    remote_name = job.name
    if frozen.type == PanelType.pasarguard:
        probe = orchestrator.get_adapter(frozen, for_delete=True)
        started = time.time()
        try:
            result = await probe.probe_group_cut(remote_name)
            if result.success and result.raw is None and remote_name.lower() != remote_name:
                remote_name = remote_name.lower()
                result = await probe.probe_group_cut(remote_name)
        finally:
            await probe.close()
        if not result.success:
            return False
        if result.raw is None:
            return True
        data = result.raw
        actual = str(data.get("id") or "")
        if not actual.isdigit() or data.get("username") != remote_name:
            return False
        if rid and rid.isdigit() and rid != job.name:
            if actual != rid:
                return False
        else:
            tag = f"Astra:{owner}" + (f"→{remote_name}" if owner != remote_name else "")
            if (data.get("note") or "").split(" | ")[0] != tag:
                return False
        rid = actual
        async with cleanup_session() as db:
            acc = await current(db)
            if acc is None:
                return True
            latest = await db.get(Panel, job.panel_id)
            if (not latest or latest.worker_id != frozen.worker_id
                    or latest.base_url != frozen.base_url or latest.type != frozen.type
                    or latest.username != frozen.username):
                return False
            if (acc.reset_confirmed_at or 0) >= started - 1:
                return False
            if result.used_traffic > acc.used_traffic:
                user = await db.get(User, job.user_id, with_for_update=True)
                if not user or user.username != owner:
                    return False
                acc.used_traffic = result.used_traffic
                acc.last_remote_raw = result.used_traffic
                await orchestrator.recount_user_used_traffic(db, user)

    adapter = orchestrator.get_adapter(frozen, for_delete=True)
    try:
        result = await adapter.delete_user(remote_name, rid or remote_name)
        return bool(result and result.success)
    finally:
        await adapter.close()


async def drain_group_cuts() -> int:
    now = int(time.time())
    async with cleanup_session() as db:
        rows = list(await db.scalars(
            select(GroupRemoteCut).where(GroupRemoteCut.due <= now)
            .order_by(GroupRemoteCut.due, GroupRemoteCut.id).limit(10)
            .with_for_update(skip_locked=True)
        ))
        if not rows:
            return 0
        acquired = set(await db.scalars(update(GroupRemoteCut).where(
            GroupRemoteCut.id.in_([r.id for r in rows]), GroupRemoteCut.due <= now
        ).values(due=now + 120).returning(GroupRemoteCut.id)))
        claimed = [r for r in rows if r.id in acquired]
        for row in claimed:
            db.expunge(row)
    if not claimed:
        return 0
    results = await asyncio.gather(
        *(asyncio.wait_for(_cut_one(job), 40) for job in claimed),
        return_exceptions=True,
    )
    confirmed = [job.id for job, result in zip(claimed, results) if result is True]
    if confirmed:
        async with cleanup_session() as db:
            await db.execute(delete(GroupRemoteCut).where(
                GroupRemoteCut.id.in_(confirmed), GroupRemoteCut.due == now + 120
            ))
    if len(confirmed) < len(claimed):
        logger.warning("group remote cuts deferred=%s", len(claimed) - len(confirmed))
    return len(claimed)


async def _group_loop() -> None:
    while True:
        try:
            if await drain_group_cuts():
                continue
        except Exception:
            logger.exception("group remote cleanup deferred")
        await asyncio.sleep(2)


async def finalize_panel_removal() -> bool:
    """Never remove credentials while a remote operation is outstanding."""
    from app.models.group import GroupPanel
    from app.api.subscription import invalidate_user_feed_cache

    now = int(time.time())
    async with cleanup_session() as db:
        pid = await db.scalar(select(PanelRemoval.panel_id).where(
            PanelRemoval.due <= now
        ).order_by(PanelRemoval.due, PanelRemoval.panel_id).limit(1))
        if pid is None:
            return False
        panel = await db.get(Panel, pid, with_for_update=True)
        task = await db.get(PanelRemoval, pid, with_for_update=True)
        if task is None or task.due > now:
            return False
        task.due = now + 15
        if not panel or panel.is_active or await db.scalar(
            select(GroupPanel.id).where(GroupPanel.panel_id == pid).limit(1)
        ):
            logger.warning("panel removal blocked panel=%s", pid)
            return True
        if await db.scalar(select(GroupRemoteCut.id).where(GroupRemoteCut.panel_id == pid).limit(1)):
            return True
        # A concurrent user deletion may have transferred work to UsernameClaim.
        for jobs in await db.scalars(select(UsernameClaim.jobs).where(UsernameClaim.due.is_not(None))):
            if any(j.get("panel_id") == pid for j in (jobs or [])):
                return True
        touched = await orchestrator.retire_panel_accounts(db, pid)
        if touched:
            task.due = now + 90
            await db.commit()
            invalidate_user_feed_cache(*set(touched))
            return True
        node = panel.type == PanelType.astra
        meta = dict(panel.meta or {}) if node else {}
        # FK cascades remove retired rows without materializing the entire fleet.
        await db.execute(delete(Panel).where(Panel.id == pid, Panel.is_active.is_(False)))
        await db.delete(task)
    if node:
        from app.services import astra_node
        await astra_node.cleanup_panel_node(pid, meta)
    logger.info("panel removal completed panel=%s", pid)
    return True


async def _panel_loop() -> None:
    while True:
        try:
            if await finalize_panel_removal():
                continue
        except Exception:
            logger.exception("panel removal deferred")
        await asyncio.sleep(5)


async def cleanup_loop() -> None:
    remote_slots = asyncio.Semaphore(12)
    await asyncio.gather(
        *(_user_loop(remote_slots) for _ in range(3)),
        _group_loop(), _panel_loop(),
    )
