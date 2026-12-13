"""Publish ready accounts without waiting for the slowest panel."""
import asyncio
import logging

log = logging.getLogger(__name__)


async def ready_batches(tasks, budget, *, stream):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget
    remaining = {task: i for i, task in enumerate(tasks)}
    while remaining:
        done, pending = await asyncio.wait(
            remaining, timeout=max(0, deadline - loop.time()),
            return_when=asyncio.FIRST_COMPLETED if stream else asyncio.ALL_COMPLETED,
        )
        if stream and done and pending:
            # Coalesce simultaneous completions into one commit/cache eviction.
            more, pending = await asyncio.wait(
                pending, timeout=min(0.25, max(0, deadline - loop.time()))
            )
            done.update(more)
        if not done or loop.time() >= deadline:
            # Caller hands still-running tasks to the durable leftover path.
            done = set(remaining)
        yield sorted(remaining.pop(task) for task in done)


def invalidate_feed(uid):
    try:
        from app.api.subscription import invalidate_user_feed_cache
        invalidate_user_feed_cache(uid)
    except Exception:
        log.warning("feed invalidation failed uid=%s", uid, exc_info=True)


_expand_slots = asyncio.Semaphore(24)


async def expand_fast_result(panel, result):
    from app.adapters.http_utils import is_share_link, is_subscription_ref
    from app.adapters.factory import _build_local
    from app.models.panel import PanelType

    if panel.type not in (PanelType.pasarguard, PanelType.marzban, PanelType.rebecca):
        return
    links = list(result.links or [])
    if not any(is_subscription_ref(x) for x in links) or any(is_share_link(x) for x in links):
        return
    try:
        async with _expand_slots:
            adapter = _build_local(panel)
            try:
                expanded = await asyncio.wait_for(adapter._expand_subscription_links(links), 6)
                shares = [x for x in expanded if is_share_link(x)]
                if shares:
                    result.links = shares
            finally:
                await adapter.close()
    except Exception:
        # Keep the original /sub reference for normal hydration and retries.
        log.debug("early expansion deferred panel=%s", panel.id, exc_info=True)
