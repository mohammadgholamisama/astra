import asyncio
import unittest
from unittest.mock import patch, AsyncMock

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from app.core.database import Base
from app.models import Panel, PanelAccount, PanelType, User, UserStatus
from app.models.user import PanelAccountStatus
from app.adapters.base import AdapterResult, UserPayload
from app.adapters.factory import _build_local
from app.services import orchestrator as orch
from app.services.provision_wave import ready_batches, expand_fast_result


class WaveTests(unittest.IsolatedAsyncioTestCase):
    def test_unlimited_cannot_be_frozen_by_stale_status(self):
        for status in (UserStatus.active, UserStatus.expired, UserStatus.limited):
            user = User(status=status, data_limit=0, expire=None)
            self.assertEqual(orch._remote_status_for_user(user), "active")
        user.status = UserStatus.disabled
        self.assertEqual(orch._remote_status_for_user(user), "disabled")
        user.status, user.data_limit = UserStatus.limited, 100
        self.assertEqual(orch._remote_status_for_user(user), "limited")
        user.status, user.expire = UserStatus.expired, 1
        self.assertEqual(orch._remote_status_for_user(user), "expired")

    async def test_timeout_keeps_jobs_alive(self):
        slow = asyncio.create_task(asyncio.sleep(0.1))
        batches = [b async for b in ready_batches([slow], 0.01, stream=True)]
        self.assertEqual(batches, [[0]])
        self.assertFalse(slow.done())
        await slow

    async def test_identity(self):
        adapter = _build_local(Panel(id=1, type=PanelType.pasarguard, base_url="https://example.invalid"))
        client = AsyncMock()
        payload = UserPayload(username="alice", status="disabled",
                              config={"_remote_id": "17", "_freeze_only": True})
        with patch.object(adapter, "_authed", AsyncMock(return_value=(client, {}))), \
             patch.object(adapter, "_set_disabled_by_id", AsyncMock(return_value=AdapterResult(success=True))) as toggle, \
             patch("app.adapters.pasarguard.ok_json") as reply:
            for name, rid in (("other", 17), ("alice", 19)):
                reply.return_value = (True, {"username": name, "id": rid})
                self.assertFalse((await adapter.modify_user(payload)).success)
                toggle.assert_not_awaited()
            reply.return_value = (True, {"username": "alice", "id": 17})
            self.assertTrue((await adapter.modify_user(payload)).success)
            toggle.assert_awaited_once_with(17, True)

    async def test_expand(self):
        panel = Panel(id=1, type=PanelType.pasarguard, base_url="https://example.invalid")
        result = AdapterResult(success=True, links=["https://example.invalid/sub/abc123"])
        with patch("app.adapters.factory._build_local", return_value=AsyncMock()) as build:
            build.return_value._expand_subscription_links.return_value = ["ss://test"]
            await expand_fast_result(panel, result)
            self.assertEqual(result.links, ["ss://test"])

    async def test_publish_before_slow_and_skip_ready(self):
        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        release, published = asyncio.Event(), asyncio.Event()
        async def create(*args, panel_id, **kwargs):
            if panel_id == 2:
                await release.wait()
            return AdapterResult(success=True, links=["ss://test"])
        with patch("app.core.database.AsyncSessionLocal", sessions), \
             patch.object(orch, "create_user_with_collision_alias", side_effect=create) as remote, \
             patch.object(orch, "hydrate_share_links_pool_safe", AsyncMock()), \
             patch("app.services.provision_wave.invalidate_feed", side_effect=lambda uid: published.set()):
            async with sessions() as db:
                user = User(id=1, username="alice", status=UserStatus.active, data_limit=0, expire=0)
                panels = [(Panel(id=i, name=str(i), type=PanelType.pasarguard,
                                 base_url="https://example.invalid"), {}, i) for i in (1, 2)]
                db.add_all([user] + [p for p, _, _ in panels])
                await db.commit()
                task = asyncio.create_task(orch.provision_user_on_panels(db, user, panels, fast=True, gaps_only=True))
                try:
                    await asyncio.wait_for(published.wait(), 3)
                    async with sessions() as read:
                        self.assertEqual((await read.get(PanelAccount, 1)).links, ["ss://test"])
                        self.assertEqual((await read.get(PanelAccount, 2)).status, PanelAccountStatus.pending)
                finally:
                    release.set()
                    await task
                await orch.provision_user_on_panels(db, user, panels, fast=True, gaps_only=True)
                self.assertEqual(remote.await_count, 2)
