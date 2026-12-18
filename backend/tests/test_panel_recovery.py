import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.database import Base
from app.models import Panel, PanelAccount, PanelType, User, UserStatus
from app.services import orchestrator, panel_usage_bulk as bulk, worker_ops


class PanelRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        for module in ("app.core.database", "app.services.panel_usage_bulk"):
            self.enterContext(patch(module + ".AsyncSessionLocal", self.sessions))
        async with self.sessions() as db:
            for i in (1, 2):
                db.add(Panel(id=i, name=str(i), type=PanelType.pasarguard,
                             base_url="https://example.invalid"))
            for i in (1, 2, 3):
                db.add(User(id=i, username=f"user{i}", status=UserStatus.limited,
                            used_traffic=100, data_limit=100))
                db.add(PanelAccount(id=i, user_id=i, panel_id=1,
                                    remote_username=f"user{i}"))
            db.add(PanelAccount(id=4, user_id=1, panel_id=2,
                                error_message=bulk.QUOTA_FROZEN_MARK))
            await db.commit()

    async def test_stale_writer_and_reset(self):
        async with self.sessions() as a, self.sessions() as b:
            older = await a.get(User, 1)
            newer = await b.get(User, 1)
            newer.used_traffic = 300
            await b.commit()
            older.used_traffic = 150
            await a.commit()
            await a.refresh(older)
            self.assertEqual(older.used_traffic, 300)
            newer.used_traffic = 0
            await b.commit()
            older.used_traffic = 400
            await a.commit()
            await a.refresh(older)
            self.assertEqual(older.used_traffic, 0)

    async def test_retry_after_outage(self):
        pending = bulk.find_unfrozen_blocked_user_ids
        self.assertEqual(await pending(limit=2), [1, 2])
        self.assertEqual(await pending(limit=2, after_id=2), [3, 1])
        result = orchestrator.AdapterResult
        modify = AsyncMock(side_effect=[result(success=False, error="HTTP 404"),
                                        result(success=True)])
        with patch.object(orchestrator, "_modify_user_all_names", modify):
            await orchestrator._freeze_quota_users([1], pending_only=True)
            self.assertIn(1, await pending())
            await orchestrator._freeze_quota_users([1], pending_only=True)
            self.assertNotIn(1, await pending())
            self.assertEqual(modify.await_count, 2)
            self.assertEqual(modify.await_args.args[1].status, "disabled")
            async with self.sessions() as db:
                user = await db.get(User, 2)
                user.status = UserStatus.active
                await db.commit()
            await orchestrator._freeze_quota_users([2], pending_only=True)
            self.assertEqual(modify.await_count, 2)

    async def test_worker_cache_and_live_reports_stay_distinct(self):
        with patch.object(worker_ops, "_REPORT_PENDING", {}), patch.object(
            worker_ops, "ensure_usage_report_worker", AsyncMock()
        ):
            await worker_ops.enqueue_usage_report(
                panel_id=1, worker_id=1, usage_map={"a": 500, "b": 300}, mode="hot"
            )
            await worker_ops.enqueue_usage_report(
                panel_id=1, worker_id=1, usage_map={"a": 400}, mode="cold", full_sync=True
            )
            row = worker_ops._REPORT_PENDING[1]
            self.assertEqual(row["live_names"], {"a", "b"})
            self.assertEqual(row["usage_map"], {"a": 500, "b": 300})
            await worker_ops.enqueue_usage_report(
                panel_id=1, worker_id=1, usage_map={"a": 600, "c": 900},
                mode="cold", dt_ms=350, full_sync=True,
            )
            self.assertEqual(row["live_names"], {"a", "b", "c"})
            self.assertEqual(row["usage_map"], {"a": 600, "b": 300, "c": 900})

    def test_partial_and_recovered_readings(self):
        now = datetime.now(timezone.utc)
        acc = PanelAccount(user_id=1, used_traffic=100, last_remote_raw=100,
                           last_sync_at=now, reset_confirmed_at=int(now.timestamp()),
                           applied_coefficient=1)
        dirty = set()
        for reading in (0, 50, 1024**3):
            bulk._apply_got_to_account(acc, reading, now=now, dirty=dirty)
        self.assertEqual(acc.used_traffic, 100)
        bulk._apply_got_to_account(acc, 1024**3, now=now, dirty=dirty, live_read=True)
        self.assertEqual(acc.used_traffic, 1024**3)
        self.assertEqual(dirty, {1})
