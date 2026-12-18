import unittest
from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.adapters.base import AdapterResult
from app.adapters.marzban import MarzbanAdapter
from app.adapters.pasarguard import PasarGuardAdapter
from app.api import users
from app.core.database import Base
from app.core.schema_sync import sync_schema_sync
from app.models import Panel, PanelAccount, PanelType, User
from app.models.user import PanelAccountStatus, UsernameClaim
from app.schemas.user import UserCreate
from app.services import orchestrator, panel_usage_bulk, user_cleanup


class UserSafety(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.enterContext(patch("app.core.database.AsyncSessionLocal", self.sessions))
        async with self.sessions() as db:
            db.add(User(username="Alice", used_traffic=300))
            for pid in (1, 2):
                db.add(Panel(id=pid, name=str(pid), type=PanelType.pasarguard,
                             base_url="https://example.invalid"))
                db.add(PanelAccount(user_id=1, panel_id=pid, remote_username="Alice",
                                    status=PanelAccountStatus.active, used_traffic=pid * 100,
                                    last_remote_raw=pid * 100))
            await db.commit()

    async def test_duplicate_never_returns_prior_subscription(self):
        async with self.sessions() as db:
            for name in ("Alice", "ALICE", "alice"):
                with self.assertRaises(HTTPException) as ctx:
                    await users.create_user(UserCreate(username=name, group_ids=[1]), db)
                self.assertEqual(ctx.exception.status_code, 409)
            db.add_all([User(username="Bob"), User(username="bOb")])
            with self.assertRaises(IntegrityError):
                await db.commit()
            await db.rollback()
            self.assertIsNone(await db.get(UsernameClaim, "bob"))

    async def test_legacy_backfill_is_repeatable(self):
        async with self.engine.begin() as conn:
            await conn.exec_driver_sql("DROP TABLE username_claims")
            await conn.exec_driver_sql("ALTER TABLE panel_accounts DROP COLUMN reset_confirmed_at")
            await conn.exec_driver_sql("UPDATE users SET username = 'ALICE' WHERE id = 1")
            await conn.run_sync(sync_schema_sync)
            await conn.run_sync(sync_schema_sync)
        async with self.sessions() as db:
            self.assertIsNotNone(await db.get(UsernameClaim, "alice"))
            self.assertEqual((await db.get(User, 1)).used_traffic, 300)
            self.assertIsNone((await db.scalar(select(PanelAccount))).reset_confirmed_at)

    async def test_cleanup_retries_only_pending_panels(self):
        async with self.sessions() as db:
            await users.delete_user("Alice", db)
        async with self.sessions() as db:
            claim = await db.get(UsernameClaim, "alice")
            self.assertEqual(len(claim.jobs), 2)
            self.assertNotIn("panel", claim.jobs[0])
            db.add(User(username="ALICE"))
            with self.assertRaises(IntegrityError):
                await db.commit()
        calls = []
        def adapter(panel, *, for_delete):
            self.assertTrue(for_delete)
            async def remove(name, rid):
                calls.append((panel.id, name))
                return AdapterResult(success=panel.id == 1, error="timeout")
            return AsyncMock(delete_user=remove, probe_group_cut=AsyncMock(
                return_value=AdapterResult(success=True, raw={"id": 77, "username": "Alice",
                                                               "note": "Astra:Alice"})))
        with patch.object(orchestrator, "get_adapter", adapter):
            await user_cleanup.drain_one()
        async with self.sessions() as db:
            claim = await db.get(UsernameClaim, "alice")
            self.assertEqual([j["panel_id"] for j in claim.jobs], [2])
            claim.due = 0
            await db.commit()
        proxy = AsyncMock()
        proxy.delete_user.return_value = AdapterResult(success=True)
        proxy.probe_group_cut.return_value = AdapterResult(success=True, raw={
            "id": 77, "username": "Alice", "note": "Astra:Alice"})
        with patch.object(orchestrator, "get_adapter", return_value=proxy):
            await user_cleanup.drain_one()
            self.assertFalse(await user_cleanup.drain_one())
        proxy.delete_user.assert_awaited_once()
        async with self.sessions() as db:
            db.add(User(username="aLiCe"))
            await db.commit()

    async def test_legacy_user_cleanup_preserves_foreign_remote(self):
        async with self.sessions() as db:
            await users.delete_user("Alice", db)
        adapter = AsyncMock()
        adapter.probe_group_cut.return_value = AdapterResult(success=True, raw={
            "id": 77, "username": "Alice", "note": "Astra:AnotherUser"
        })
        with patch.object(orchestrator, "get_adapter", return_value=adapter):
            self.assertTrue(await user_cleanup.drain_one())
        adapter.delete_user.assert_not_awaited()
        async with self.sessions() as db:
            claim = await db.get(UsernameClaim, "alice")
            self.assertEqual(len(claim.jobs), 2)
            claim.due = 0
            await db.commit()
        adapter.probe_group_cut.return_value = AdapterResult(success=True)
        with patch.object(orchestrator, "get_adapter", return_value=adapter):
            self.assertTrue(await user_cleanup.drain_one())
        adapter.delete_user.assert_not_awaited()
        async with self.sessions() as db:
            self.assertIsNone(await db.get(UsernameClaim, "alice"))

    async def test_partial_reset_keeps_failed_counter(self):
        def adapter(panel):
            mock = AsyncMock()
            mock.reset_usage.return_value = AdapterResult(success=panel.id == 1, error="timeout")
            return mock
        self.enterContext(patch.object(orchestrator, "get_adapter", adapter))
        async with self.sessions() as db:
            user = await db.get(User, 1)
            await orchestrator.reset_user_traffic_on_panels(db, user, sync_after=False)
            await db.commit()
            rows = list(await db.scalars(select(PanelAccount).order_by(PanelAccount.panel_id)))
            self.assertEqual([r.used_traffic for r in rows], [0, 200])
            self.assertEqual([r.last_remote_raw for r in rows], [0, 200])
            self.assertEqual(user.used_traffic, 200)
            self.assertEqual(user.lifetime_used_traffic, 100)
            self.assertIsNone(rows[1].reset_confirmed_at)
            self.assertIsNotNone(rows[0].reset_confirmed_at)

    async def test_failed_pasarguard_post_cannot_be_masked_by_get(self):
        adapter = AsyncMock()
        adapter._resolve_numeric_user_id.return_value = 123
        with patch.object(MarzbanAdapter, "reset_usage", return_value=AdapterResult(success=False)):
            result = await PasarGuardAdapter.reset_usage(adapter, "Alice", "123")
        self.assertFalse(result.success)
        adapter.get_usage.assert_not_awaited()
        adapter._set_disabled_by_id.assert_not_awaited()

    def test_large_valid_jump_after_reset_window(self):
        now = datetime.now(timezone.utc)
        for stamp in (None, int(now.timestamp()) - 121):
            acc = PanelAccount(user_id=1, used_traffic=0, last_remote_raw=0,
                               last_sync_at=now, reset_confirmed_at=stamp)
            panel_usage_bulk._apply_got_to_account(acc, 1024**3, now=now, dirty=set())
            self.assertEqual(acc.used_traffic, 1024**3)

    async def test_bulk_rejects_case_variant_before_provisioning(self):
        from app.schemas.user import UserBulkCreate

        async with self.sessions() as db:
            db.add(User(username="Example_2"))
            await db.commit()
            body = UserBulkCreate(username_prefix="EXAMPLE", count=2, group_ids=[1])
            with self.assertRaises(HTTPException) as ctx:
                await users.create_users_bulk(body, db)
            self.assertEqual(ctx.exception.status_code, 409)
            self.assertIsNone(await db.get(UsernameClaim, "example_1"))

    async def test_late_live_report_before_reset_ignored(self):
        async with self.sessions() as db:
            acc = await db.scalar(select(PanelAccount).where(PanelAccount.panel_id == 1))
            acc.reset_confirmed_at = 100
            acc.used_traffic = acc.last_remote_raw = 0
            await db.commit()
            await panel_usage_bulk.apply_usage_map_to_panel(
                db, 1, {"Alice": 800}, sample_times={"alice": 99}, live_read=True
            )
            self.assertEqual(acc.used_traffic, 0)

    async def test_pasarguard_replacement_identity_stops_delete(self):
        import httpx

        adapter = PasarGuardAdapter("https://example.invalid", None, None, None)
        client = AsyncMock()
        client.get.return_value = httpx.Response(200, json={"id": 456, "username": "Alice"})
        with patch.object(adapter, "_authed", return_value=(client, {})):
            result = await adapter.delete_user("Alice", "123")
        self.assertFalse(result.success)
        client.delete.assert_not_awaited()

    async def test_unknown_worker_mutation_is_not_replayed(self):
        from app.services import worker_client as worker

        local = AsyncMock()
        proxy = worker.WorkerRoutedAdapter(
            object(), local, worker_id=1, worker_base_url="https://example.invalid", worker_token=""
        )
        with patch.object(worker, "worker_health_cached", return_value=(True, "")), \
             patch.object(worker, "mark_worker_health"), \
             patch.object(worker, "exec_on_worker",
                          return_value=AdapterResult(success=False, error="worker unreachable")):
            self.assertFalse((await proxy.reset_usage("Alice")).success)
            self.assertFalse((await proxy.delete_user("Alice")).success)
        local.reset_usage.assert_not_awaited()
        local.delete_user.assert_not_awaited()

    async def test_uncommitted_delete_does_not_enqueue(self):
        async with self.sessions() as db:
            with patch.object(db, "commit", side_effect=RuntimeError("aborted")):
                with self.assertRaises(RuntimeError):
                    await users.delete_user("Alice", db)
            await db.rollback()
        self.assertFalse(await user_cleanup.drain_one())
        async with self.sessions() as db:
            self.assertIsNotNone(await db.get(User, 1))

    async def test_active_reset_blocks_removal_and_second_reset(self):
        import time

        async with self.sessions() as db:
            claim = await db.get(UsernameClaim, "alice")
            claim.reset_until = int(time.time()) + 120
            await db.commit()
            for operation in (users.reset_user_traffic, users.delete_user):
                with self.assertRaises(HTTPException) as ctx:
                    await operation("Alice", db)
                self.assertEqual(ctx.exception.status_code, 409)
                await db.rollback()

    async def test_parallel_case_variants_only_one_commits(self):
        import asyncio
        import tempfile

        engine = self.engine
        if engine.dialect.name == "sqlite":
            tmp = self.enterContext(tempfile.TemporaryDirectory())
            engine = create_async_engine(f"sqlite+aiosqlite:///{tmp}/claims.sqlite")
            self.addAsyncCleanup(engine.dispose)
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine)

        async def create(name):
            async with sessions() as db:
                db.add(User(username=name))
                try:
                    await db.commit()
                    return True
                except IntegrityError:
                    await db.rollback()
                    return False

        results = await asyncio.gather(create("Parallel"), create("pARALLEL"))
        self.assertEqual(sum(results), 1)

    async def test_real_growth_persists_through_bulk_apply(self):
        async with self.sessions() as db:
            dirty = await panel_usage_bulk.apply_usage_map_to_panel(db, 1, {"Alice": 1024**3})
            self.assertIn(1, dirty)
            await db.commit()
        async with self.sessions() as db:
            acc = await db.scalar(select(PanelAccount).where(PanelAccount.panel_id == 1))
            self.assertEqual(acc.used_traffic, 1024**3)
            self.assertEqual(acc.last_remote_raw, 1024**3)

    async def test_worker_recount_loads_retired_meter_metadata(self):
        from app.services.worker_ops import _refresh_report_user_totals

        async with self.sessions() as db:
            acc = await db.scalar(select(PanelAccount).where(PanelAccount.panel_id == 1))
            acc.status = PanelAccountStatus.deleted
            acc.remote_id = "123"
            acc.last_sync_at = datetime.now(timezone.utc)
            await db.commit()
        async with self.sessions() as db:
            users = await _refresh_report_user_totals(db, {1})
            self.assertEqual(users[0].used_traffic, 300)

    async def test_quota_probe_persists_and_respects_ownership(self):
        from app.services.usage_priority import _quota_probes
        async with self.sessions() as db:
            user = await db.get(User, 1)
            user.data_limit = 1000
            for pid in (1, 2):
                (await db.get(Panel, pid)).worker_id = 7
            (await db.get(PanelAccount, 2)).remote_username = "Alice2"
            await db.commit()
        for _ in range(2):
            rows = await _quota_probes(7, 100)
            self.assertEqual([(r["panel_id"], r["remote_username"]) for r in rows], [(1, "Alice")])
            self.assertTrue(rows[0]["quota_probe"])
        self.assertEqual(await _quota_probes(8, 100), [])
        async with self.sessions() as db:
            row = await db.get(PanelAccount, 1)
            row.status = PanelAccountStatus.pending
            row.remote_id = "123"
            row.reset_confirmed_at = 100
            await db.commit()
        self.assertEqual(len(await _quota_probes(7, 100)), 1)
        async with self.sessions() as db:
            (await db.get(User, 1)).data_limit = 0
            await db.commit()
        self.assertEqual(await _quota_probes(7, 100), [])

    async def test_redis_command_wakes_once_without_waiting_for_more(self):
        from unittest.mock import MagicMock
        from app.services import worker_commands as commands
        async with self.sessions() as db:
            user = await db.get(User, 1)
            user.status = "limited"
            user.data_limit = 100
            await db.commit()
        redis = MagicMock()
        redis.lrange.return_value = [b'{"op":"KILL_USER","user_id":9}', b'{"op":"KILL_USER","user_id":1}']
        redis.lpop.return_value = None
        redis.blpop.return_value = ("queue", b'{"op":"KILL_USER","user_id":1}')
        with patch("app.core.redis_cache.get_redis", return_value=redis), patch.object(commands, "_QUEUES", {}):
            commands.enqueue_command(7, {"op": "KILL_USER", "user_id": 1})
            self.assertFalse(commands._QUEUES)
            redis.pipeline.return_value.delete.assert_not_called()
            redis.pipeline.return_value.lrem.assert_called_once_with(
                commands._redis_key(7), 1, redis.lrange.return_value[1]
            )
            result = await commands.take_commands(7, limit=20, timeout=1)
            redis.blpop.assert_called_once()
            self.assertEqual(len(result), 1)

    async def test_freeze_does_not_guess_missing_or_foreign_name(self):
        from app.adapters.base import UserPayload
        adapter = AsyncMock()
        for remote in (None, "Alice2"):
            result = await orchestrator._modify_user_all_names(
                adapter, UserPayload(username="Alice", status="disabled", config={"_freeze_only": True}),
                astra_username="Alice", panel_id=1, group_id=1, remote_username=remote,
                remote_id=None, uuid=None, timeout=1,
            )
            self.assertFalse(result.success)
        adapter.modify_user.assert_not_awaited()

    async def test_reset_releases_connection_before_http_and_commits_before_sync(self):
        async with self.sessions() as db:
            user = await db.get(User, 1)
            checked = []
            async def reset(*args):
                checked.append(not db.in_transaction())
                return AdapterResult(success=True)
            adapter = AsyncMock()
            adapter.reset_usage.side_effect = reset
            async def fail_sync(*args, **kwargs):
                raise RuntimeError("sync timeout")
            with patch.object(orchestrator, "get_adapter", return_value=adapter), \
                 patch.object(orchestrator, "sync_modify_user", side_effect=fail_sync):
                with self.assertRaisesRegex(RuntimeError, "sync timeout"):
                    await orchestrator.reset_user_traffic_on_panels(db, user)
            self.assertEqual(checked, [True, True])
        async with self.sessions() as db:
            user = await db.get(User, 1)
            self.assertEqual(user.used_traffic, 0)
            self.assertEqual(user.lifetime_used_traffic, 300)

    async def test_reset_skips_account_replaced_while_waiting(self):
        async def reset(*args):
            async with self.sessions() as other:
                row = await other.get(PanelAccount, 1)
                row.remote_id = "456"
                await other.commit()
            return AdapterResult(success=True)
        adapter = AsyncMock()
        adapter.reset_usage.side_effect = reset
        with patch.object(orchestrator, "get_adapter", return_value=adapter):
            async with self.sessions() as db:
                result = await orchestrator.reset_user_traffic_on_panels(
                    db, await db.get(User, 1), panel_ids={1}, sync_after=False
                )
                self.assertFalse(result[0]["ok"])
                self.assertEqual((await db.get(PanelAccount, 1)).used_traffic, 100)

    async def test_pasarguard_reset_push_modifies_only_confirmed_identity_and_cap(self):
        from app.adapters.base import UserPayload
        adapter = AsyncMock()
        adapter._want_disabled = PasarGuardAdapter._want_disabled
        adapter._resolve_numeric_user_id.return_value = 123
        adapter._set_disabled_by_id.return_value = AdapterResult(success=True)
        client = AsyncMock()
        adapter._authed.return_value = client, {}
        with patch("app.adapters.pasarguard.ok_json", return_value=(True, {})):
            result = await PasarGuardAdapter.modify_user(
                adapter, UserPayload(username="Alice", data_limit=100,
                                     config={"_reset_quota_only": True, "_remote_id": "123"})
            )
        self.assertTrue(result.success)
        self.assertEqual(client.put.await_args.kwargs["json"], {"data_limit": 100})
        adapter._resolve_numeric_user_id.assert_awaited_once_with("Alice", hint="123")
        adapter._set_disabled_by_id.assert_awaited_once_with(123, False)

    async def test_freeze_confirmation_preserves_saved_config(self):
        async with self.sessions() as db:
            user = await db.get(User, 1)
            user.data_limit = 100
            user.status = "limited"
            row = await db.get(PanelAccount, 1)
            row.links = ["vless://example"]
            row.links_by_group = {"1": ["vless://example"]}
            await db.commit()
        await orchestrator._remount_freeze_marks(1, [(1, True)])
        async with self.sessions() as db:
            row = await db.get(PanelAccount, 1)
            self.assertEqual(row.error_message, panel_usage_bulk.QUOTA_FROZEN_MARK)
            self.assertEqual(row.links, ["vless://example"])
            self.assertEqual(row.links_by_group, {"1": ["vless://example"]})


    async def test_cancel_stale_disable_after_renewal(self):
        from app.services.worker_commands import _current_commands
        self.assertEqual(await _current_commands([{"op": "KILL_USER", "user_id": 1}]), [])
