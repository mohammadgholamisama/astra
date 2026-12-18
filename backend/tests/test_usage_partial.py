import asyncio
import unittest
from unittest.mock import AsyncMock, patch
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from app.core.database import Base
from app.models import Panel, PanelAccount, PanelType, User, UserStatus
from app.models.user import PanelAccountStatus
from app.services import orchestrator as orch


class PartialUsageTests(unittest.IsolatedAsyncioTestCase):
    async def test_publish_while_other_panel_stalls(self):
        await self._check_partial(edge=False)

    async def test_edge_publishes_before_stalled_panel(self):
        await self._check_partial(edge=True)

    async def _check_partial(self, edge):
        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as db:
            db.add(User(id=1, username="alice", status=UserStatus.active, used_traffic=150, data_limit=1000))
            for pid in (1, 2):
                db.add(Panel(id=pid, name=str(pid), type=PanelType.pasarguard,
                             base_url="https://example.invalid"))
                db.add(PanelAccount(id=pid, panel_id=pid, user_id=1,
                                    remote_username="alice", status=PanelAccountStatus.active,
                                    used_traffic=100 if pid == 1 else 50,
                                    applied_coefficient=1))
            await db.commit()
        release = asyncio.Event()
        published = asyncio.Event()

        def adapter(panel):
            async def read(*args, **kwargs):
                if panel.id == 2:
                    await release.wait()
                    return orch.AdapterResult(success=False, error="timeout")
                return orch.AdapterResult(success=True, used_traffic=250, remote_username="alice")
            proxy = AsyncMock(require_worker=False)
            proxy._local.get_usage.side_effect = read
            proxy.get_usage.side_effect = AssertionError("unexpected worker fallback")
            return proxy

        with patch("app.core.panel_circuit.panel_circuit_open", return_value=True), \
             patch("app.core.database.AsyncSessionLocal", sessions), \
             patch("app.services.usage_priority.enqueue_user_remotes", AsyncMock()), \
             patch.object(orch, "get_adapter", side_effect=adapter), \
             patch("app.api.subscription.invalidate_user_feed_cache", side_effect=lambda uid: published.set()):
            task = asyncio.create_task(orch._refresh_usage_pool_safe_inner(1, force=True, sub_live=not edge, edge=edge))
            try:
                await asyncio.wait_for(published.wait(), 3)
                async with sessions() as db:
                    self.assertEqual((await db.get(User, 1)).used_traffic, 300)
                    self.assertEqual((await db.get(PanelAccount, 2)).used_traffic, 50)
            finally:
                release.set()
                result = await task
            self.assertEqual(result[0], 300)

    async def test_subscription_coalesces_overlapping_refreshes(self):
        from app.api import subscription
        release = asyncio.Event()
        async def hold(uid):
            await release.wait()

        with patch.object(subscription, "_bg_usage_pull", side_effect=hold) as pull, \
             patch.object(subscription, "_bg_usage_last", {}), \
             patch.object(subscription, "_bg_usage_running", set()):
            subscription._schedule_bg_usage(1)
            await asyncio.sleep(0)
            subscription._bg_usage_last.clear()
            subscription._schedule_bg_usage(1)
            await asyncio.sleep(0)
            pull.assert_awaited_once_with(1)
            release.set()
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertFalse(subscription._bg_usage_running)
