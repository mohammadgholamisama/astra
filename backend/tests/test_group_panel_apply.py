import time
import unittest
from tempfile import TemporaryDirectory
from pathlib import Path
from unittest.mock import AsyncMock, patch

from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.adapters.base import AdapterResult
from app.core.database import Base
from app.models.group import Group, GroupCategory, GroupPanel, UserGroup
from app.models.panel import Panel, PanelType
from app.models.user import PanelAccount, PanelAccountStatus, User, UserStatus
from app.services import orchestrator


class GroupPanelApplyTests(unittest.IsolatedAsyncioTestCase):
    async def test_user_group_cut_deletes_pre_retired_remote_and_protects_live_twin(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with sessions() as db:
                db.add_all([
                    Group(id=1, name="Removed"), Group(id=2, name="Kept"),
                    Panel(id=1, name="Old", type=PanelType.marzban, base_url="https://old.invalid"),
                    Panel(id=2, name="Shared", type=PanelType.marzban, base_url="https://shared.invalid"),
                    User(id=1, username="alice", used_traffic=50),
                    UserGroup(user_id=1, group_id=2),
                    PanelAccount(id=1, user_id=1, panel_id=1, group_id=1,
                                 remote_username="alice_g1", status=PanelAccountStatus.deleted,
                                 used_traffic=50, error_message="pending"),
                    PanelAccount(id=2, user_id=1, panel_id=2, group_id=1,
                                 remote_username="alice", status=PanelAccountStatus.deleted,
                                 links=["old-link"]),
                    PanelAccount(id=3, user_id=1, panel_id=2, group_id=2,
                                 remote_username="alice", status=PanelAccountStatus.active,
                                 links=["live-link"]),
                ])
                await db.commit()
                user = await db.get(User, 1)
                adapter = AsyncMock()
                adapter.delete_user.return_value = AdapterResult(success=True)
                with patch.object(orchestrator, "get_adapter", return_value=adapter):
                    outcomes = await orchestrator.sync_delete_user_group_accounts(db, user, [1])
                    self.assertEqual(len(outcomes), 1)
                    self.assertTrue(outcomes[0]["ok"])
                    self.assertEqual(await orchestrator.sync_delete_user_group_accounts(db, user, [1]), [])
                adapter.delete_user.assert_awaited_once_with("alice_g1", "alice_g1")
                removed = await db.get(PanelAccount, 1)
                self.assertEqual(removed.used_traffic, 50)
                self.assertIsNone(removed.error_message)
                self.assertEqual((await db.get(PanelAccount, 2)).links, [])
                self.assertEqual((await db.get(PanelAccount, 3)).links, ["live-link"])
        finally:
            await engine.dispose()

    async def test_apply_adds_eligible_users_and_retries_only_the_removed_remote(self):
        with TemporaryDirectory() as tmp:
            engine = create_async_engine(f"sqlite+aiosqlite:///{Path(tmp) / 'apply.db'}")
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            try:
                async with engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)
                async with sessions() as db:
                    db.add_all([
                        Group(id=1, name="Edited"), Group(id=2, name="Other"),
                        Panel(id=1, name="Removed", type=PanelType.marzban, base_url="https://old.invalid"),
                        Panel(id=2, name="Added", type=PanelType.marzban, base_url="https://new.invalid"),
                        GroupPanel(group_id=1, panel_id=2), GroupPanel(group_id=2, panel_id=1),
                        User(id=1, username="alice", data_limit=1000, used_traffic=50),
                        User(id=2, username="bob", expire=int(time.time()) - 10),
                        User(id=3, username="carol", data_limit=20, used_traffic=20),
                        UserGroup(user_id=1, group_id=1), UserGroup(user_id=1, group_id=2),
                        UserGroup(user_id=2, group_id=1), UserGroup(user_id=3, group_id=1),
                        PanelAccount(id=1, user_id=1, group_id=1, panel_id=1, remote_username="alice_g1",
                                     status=PanelAccountStatus.active, links=["vless://old@example.invalid:443"],
                                     used_traffic=50),
                        PanelAccount(id=2, user_id=1, group_id=2, panel_id=1, remote_username="alice_g2",
                                     status=PanelAccountStatus.active, links=["vless://keep@example.invalid:443"]),
                    ])
                    await db.commit()

                adapter = AsyncMock()
                unavailable = AdapterResult(success=False, error="connection unavailable")
                adapter.delete_user.side_effect = [unavailable, unavailable, AdapterResult(success=True)]
                adapter.modify_user.return_value = AdapterResult(success=True)

                async def provision(db, user, targets, **kwargs):
                    for panel, _, group in targets:
                        db.add(PanelAccount(user_id=user.id, panel_id=panel.id, group_id=group,
                                            remote_username=user.username, status=PanelAccountStatus.active,
                                            links=["vless://new@example.invalid:443"]))
                    await db.commit()

                with (
                    patch("app.services.group_configs._get_sample_user", return_value=object()),
                    patch("app.core.database.AsyncSessionLocal", sessions),
                    patch.object(orchestrator, "get_adapter", return_value=adapter),
                    patch.object(orchestrator, "provision_user_on_panels", side_effect=provision) as create,
                    patch.object(orchestrator, "expand_subscription_refs_for_accounts", new_callable=AsyncMock, return_value=0),
                    patch("app.api.subscription.invalidate_user_feed_cache"),
                    patch("app.services.ops_progress.start_group_resync", return_value="apply-test"),
                ):
                    async with sessions() as db:
                        await orchestrator.resync_users_for_group(db, 1, removed_panel_ids=[1, 2])
                    async with sessions() as db:
                        removed = await db.get(PanelAccount, 1)
                        self.assertEqual(removed.status, PanelAccountStatus.deleted)
                        self.assertEqual(removed.links, [])
                        self.assertEqual(removed.used_traffic, 50)
                        self.assertEqual(removed.error_message, "connection unavailable")
                    async with sessions() as db:
                        await orchestrator.resync_users_for_group(db, 1)

                self.assertEqual(create.call_count, 1)
                self.assertEqual([call.args[0] for call in adapter.delete_user.await_args_list], ["alice_g1"] * 3)
                async with sessions() as db:
                    removed = await db.get(PanelAccount, 1)
                    self.assertIsNone(removed.error_message)
                    self.assertEqual((await db.get(PanelAccount, 2)).links, ["vless://keep@example.invalid:443"])
                    added = list((await db.scalars(select(PanelAccount).where(PanelAccount.panel_id == 2))).all())
                    self.assertEqual([(a.user_id, a.group_id, a.links) for a in added],
                                     [(1, 1, ["vless://new@example.invalid:443"])])
            finally:
                await engine.dispose()

    def test_expired_exhausted_or_disabled_users_are_not_provisioned(self):
        for fields in (
            dict(expire=int(time.time()) - 1),
            dict(data_limit=50, used_traffic=50),
            dict(status=UserStatus.disabled),
        ):
            user = User(username="sample", status=UserStatus.active)
            for key, value in fields.items():
                setattr(user, key, value)
            self.assertFalse(orchestrator._group_apply_can_provision(user))

    async def test_apply_leaves_a_linkless_remote_pending_instead_of_reporting_success(self):
        engine = create_async_engine("sqlite+aiosqlite://")
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with sessions() as db:
                db.add_all([
                    Group(id=1, name="Test apply"),
                    Panel(id=1, name="Existing", type=PanelType.pasarguard, base_url="https://existing.invalid"),
                    Panel(id=2, name="New", type=PanelType.pasarguard, base_url="https://new.invalid"),
                    GroupPanel(group_id=1, panel_id=1), GroupPanel(group_id=1, panel_id=2),
                    User(id=1, username="alice", status=UserStatus.active),
                    UserGroup(user_id=1, group_id=1),
                    PanelAccount(id=1, user_id=1, panel_id=1, group_id=1, remote_username="alice",
                                 status=PanelAccountStatus.active, links=["vless://old@example.invalid:443"]),
                    PanelAccount(id=2, user_id=1, panel_id=2, group_id=1, remote_username="alice",
                                 status=PanelAccountStatus.active, links=[]),
                ])
                await db.commit()
            with (
                patch("app.core.database.AsyncSessionLocal", sessions),
                patch.object(orchestrator, "provision_user_on_panels", new_callable=AsyncMock) as provision,
                patch("app.api.subscription.invalidate_user_feed_cache"),
                patch("app.services.ops_progress.start_group_resync", return_value="linkless-test"),
            ):
                async with sessions() as db:
                    self.assertEqual(await orchestrator.resync_users_for_group(db, 1), 0)
                self.assertEqual(provision.await_count, 2)
                for call in provision.await_args_list:
                    self.assertEqual([panel.id for panel, _, _ in call.args[2]], [2])
            async with sessions() as db:
                pending = await db.get(PanelAccount, 2)
                self.assertEqual(pending.status, PanelAccountStatus.pending)
                self.assertEqual(pending.links, [])
                self.assertTrue(pending.error_message)
        finally:
            await engine.dispose()

    async def test_manual_apply_does_not_restart_the_running_wave(self):
        lock = orchestrator._group_resync_lock(817)
        with patch.object(orchestrator, "mark_group_resync_dirty") as restart:
            async with lock:
                self.assertEqual(await orchestrator.resync_users_for_group(None, 817, skip_if_running=True), 0)
        restart.assert_not_called()

    async def test_categorized_panel_edit_binds_and_provisions_only_the_edited_group(self):
        engine = create_async_engine("sqlite+aiosqlite://")
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with sessions() as db:
                db.add_all([
                    GroupCategory(id=1, name="Category"),
                    Group(id=1, name="Edited", category_id=1),
                    Group(id=2, name="Other category group", category_id=1),
                    Group(id=3, name="Standalone"),
                    Panel(id=1, name="New", type=PanelType.pasarguard, base_url="https://new.invalid"),
                    GroupPanel(group_id=1, panel_id=1), GroupPanel(group_id=2, panel_id=1),
                    User(id=1, username="alice", source_category_id=1, status=UserStatus.active),
                    UserGroup(user_id=1, group_id=3, sort_order=4),
                ])
                await db.commit()

            async def provision(db, user, targets, **kwargs):
                for panel, _, group in targets:
                    db.add(PanelAccount(user_id=user.id, panel_id=panel.id, group_id=group,
                                        remote_username=user.username, status=PanelAccountStatus.active,
                                        links=["vless://new@example.invalid:443"]))
                await db.commit()

            with (
                patch("app.core.database.AsyncSessionLocal", sessions),
                patch.object(orchestrator, "provision_user_on_panels", side_effect=provision) as create,
                patch("app.api.subscription.invalidate_user_feed_cache"),
                patch("app.services.ops_progress.start_group_resync", return_value="category-test"),
            ):
                async with sessions() as db:
                    self.assertEqual(await orchestrator.resync_users_for_group(db, 1), 1)
                async with sessions() as db:
                    self.assertEqual(await orchestrator.resync_users_for_group(db, 1), 0)
            self.assertEqual(create.await_count, 1)
            async with sessions() as db:
                groups = (await db.execute(
                    select(UserGroup.group_id, UserGroup.sort_order).order_by(UserGroup.sort_order)
                )).all()
                self.assertEqual(groups, [(3, 4), (1, 5)])
        finally:
            await engine.dispose()

    async def test_bulk_category_binding_adds_all_enabled_groups_once(self):
        engine = create_async_engine("sqlite+aiosqlite://")
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with sessions() as db:
                db.add_all([
                    GroupCategory(id=1, name="Category"),
                    Group(id=1, name="Second", category_id=1, sort_order=20),
                    Group(id=2, name="First", category_id=1, sort_order=10),
                    Group(id=3, name="Manual"),
                    Group(id=4, name="Disabled", category_id=1, is_disabled=True),
                    User(id=1, username="alice", source_category_id=1),
                    User(id=2, username="bob"),
                    User(id=3, username="ag_sample", source_category_id=1),
                    User(id=4, username="agency", source_category_id=1),
                    UserGroup(user_id=1, group_id=3, sort_order=4),
                ])
                await db.flush()
                self.assertEqual(await orchestrator.bind_missing_category_groups(db, 1), {1, 2})
                self.assertEqual(await orchestrator.bind_missing_category_groups(db, 1), set())
                self.assertEqual((await db.execute(
                    select(UserGroup.user_id, UserGroup.group_id, UserGroup.sort_order)
                    .order_by(UserGroup.user_id, UserGroup.sort_order)
                )).all(), [(1, 3, 4), (1, 2, 5), (1, 1, 6), (4, 2, 0), (4, 1, 1)])
        finally:
            await engine.dispose()

    async def test_group_cut_survives_retry_preserves_meter_and_skips_shared_remote(self):
        from app.models.user import GroupRemoteCut
        from app.services.user_cleanup import drain_group_cuts

        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with sessions() as db:
                db.add_all([
                    Group(id=1, name="Removed"), Group(id=2, name="Kept"),
                    Panel(id=1, name="Old", type=PanelType.pasarguard, base_url="https://old.invalid"),
                    Panel(id=2, name="Shared", type=PanelType.marzban, base_url="https://shared.invalid"),
                    User(id=1, username="alice", used_traffic=50),
                    PanelAccount(id=1, user_id=1, panel_id=1, group_id=1,
                                 remote_username="alice", remote_id="77", used_traffic=50),
                    PanelAccount(id=2, user_id=1, panel_id=2, group_id=1, remote_username="alice"),
                    PanelAccount(id=3, user_id=1, panel_id=2, group_id=2, remote_username="alice",
                                 status=PanelAccountStatus.active),
                ])
                await db.commit()
                await orchestrator.clear_group_panel_share_links(db, 1, [1, 2])
                await db.commit()
            adapter = AsyncMock()
            adapter.probe_group_cut.return_value = AdapterResult(
                success=True, raw={"id": 77, "username": "alice"}, used_traffic=80)
            adapter.delete_user.side_effect = [TimeoutError(), AdapterResult(success=True)]
            with (
                patch("app.core.database.AsyncSessionLocal", sessions),
                patch("app.adapters.factory._build_local", return_value=adapter),
                patch.object(orchestrator, "get_adapter", return_value=adapter),
            ):
                self.assertEqual(await drain_group_cuts(), 2)
                async with sessions() as db:
                    job = (await db.scalars(select(GroupRemoteCut))).one()
                    self.assertEqual(job.account_id, 1)
                    self.assertEqual((await db.get(PanelAccount, 1)).used_traffic, 80)
                    self.assertGreaterEqual((await db.get(User, 1)).used_traffic, 50)
                    job.due = 0
                    await db.commit()
                self.assertEqual(await drain_group_cuts(), 1)
                self.assertEqual(await drain_group_cuts(), 0)
                self.assertEqual(adapter.delete_user.await_count, 2)
                adapter.delete_user.assert_awaited_with("alice", "77")
        finally:
            await engine.dispose()

    async def test_panel_removal_waits_for_confirmed_cleanup_and_late_creates(self):
        from app.api.panels import delete_panel, remote_cuts
        from app.models.user import GroupRemoteCut, PanelRemoval
        from app.services.user_cleanup import drain_group_cuts, finalize_panel_removal
        from sqlalchemy import event

        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        @event.listens_for(engine.sync_engine, "connect")
        def foreign_keys(conn, _):
            conn.execute("PRAGMA foreign_keys=ON")

        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with sessions() as db:
                db.add_all([Group(id=1, name="Keep"), User(id=1, username="alice", used_traffic=140),
                            Panel(id=1, name="Old", type=PanelType.pasarguard, base_url="https://old.invalid"),
                            Panel(id=2, name="Live", type=PanelType.marzban, base_url="https://live.invalid")])
                await db.flush()
                db.add_all([GroupPanel(group_id=1, panel_id=1), GroupPanel(group_id=1, panel_id=2),
                            PanelAccount(id=1, user_id=1, panel_id=1, group_id=None, remote_username="alice_p1",
                                         remote_id="77", used_traffic=100, links=["old"]),
                            PanelAccount(id=2, user_id=1, panel_id=2, group_id=1, remote_username="alice",
                                         links=["keep"], status=PanelAccountStatus.active)])
                await db.commit()
                self.assertEqual((await delete_panel(1, db))["remote_pending"], 1)
                self.assertEqual((await delete_panel(1, db))["remote_pending"], 1)
                self.assertEqual((await db.get(PanelAccount, 1)).links, [])
                self.assertFalse((await db.get(Panel, 1)).is_active)
                self.assertEqual((await remote_cuts(db))["removing"], [1])
                (await db.get(PanelRemoval, 1)).due = 0
                await db.commit()
            adapter = AsyncMock()
            adapter.probe_group_cut.return_value = AdapterResult(
                success=True, raw={"id": 78, "username": "alice_p1"})
            with (
                patch("app.core.database.AsyncSessionLocal", sessions),
                patch("app.adapters.factory._build_local", return_value=adapter),
                patch.object(orchestrator, "get_adapter", return_value=adapter),
            ):
                self.assertEqual(await drain_group_cuts(), 1)
                adapter.delete_user.assert_not_awaited()
                await finalize_panel_removal()
                async with sessions() as db:
                    self.assertIsNotNone(await db.get(Panel, 1))
                    (await db.scalar(select(GroupRemoteCut))).due = 0
                    await db.commit()
                adapter.probe_group_cut.return_value = AdapterResult(success=True)
                self.assertEqual(await drain_group_cuts(), 1)
                async with sessions() as db:
                    await orchestrator._queue_late_creation(db, await db.get(PanelAccount, 1),
                        AdapterResult(success=True, remote_username="alice_p1", remote_id="79"))
                    (await db.get(PanelRemoval, 1)).due = 0
                    await db.commit()
                adapter.probe_group_cut.return_value = AdapterResult(
                    success=True, raw={"id": 79, "username": "alice_p1"})
                adapter.delete_user.return_value = AdapterResult(success=True)
                self.assertEqual(await drain_group_cuts(), 1)
                adapter.delete_user.assert_awaited_once_with("alice_p1", "79")
                await finalize_panel_removal()
                async with sessions() as db:
                    self.assertIsNone(await db.get(Panel, 1))
                    self.assertIsNone(await db.get(PanelAccount, 1))
                    self.assertEqual((await db.get(PanelAccount, 2)).links, ["keep"])
                    self.assertEqual((await db.get(User, 1)).used_traffic, 140)
                    self.assertEqual((await remote_cuts(db))["removing"], [])
        finally:
            await engine.dispose()

    async def test_bulk_cut_rolls_back_repeats_and_keeps_other_claims(self):
        from sqlalchemy import func, insert
        from app.models.user import GroupRemoteCut

        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with sessions() as db:
                db.add_all([Group(id=1, name="Removed"), Group(id=2, name="Shared"),
                            Panel(id=1, name="First", type=PanelType.pasarguard, base_url="https://test.invalid"),
                            GroupPanel(group_id=2, panel_id=1),
                            UserGroup(user_id=1, group_id=1), UserGroup(user_id=1, group_id=2),
                            UserGroup(user_id=2, group_id=1)])
                await db.execute(insert(User), [dict(id=i, username=f"user{i}") for i in range(1, 2006)])
                await db.execute(insert(PanelAccount), [
                    dict(id=i, user_id=i, group_id=1 if i > 2 else None,
                         panel_id=1, remote_username=f"user{i}", status=PanelAccountStatus.active,
                         used_traffic=10, links=["link"]) for i in range(1, 2006)
                ])
                await db.commit()
                await orchestrator.clear_group_panel_share_links(db, 1, [1])
                await db.rollback()
                self.assertIsNone(await db.scalar(select(GroupRemoteCut)))
                self.assertEqual(len(await orchestrator.clear_group_panel_share_links(db, 1, [1])), 2004)
                await db.commit()
                self.assertEqual(await orchestrator.clear_group_panel_share_links(db, 1, [1]), [])
                self.assertEqual(await db.scalar(select(func.count()).select_from(GroupRemoteCut)), 2004)
                self.assertEqual((await db.get(PanelAccount, 1)).links, ["link"])
                self.assertEqual((await db.get(PanelAccount, 2)).links, [])
                self.assertEqual(await db.scalar(select(func.sum(PanelAccount.used_traffic))), 20050)
        finally:
            await engine.dispose()

    async def test_unlink_checks_historical_pasarguard_once_and_keeps_mixed_case_twin(self):
        from app.models.user import GroupRemoteCut
        from app.services.user_cleanup import drain_group_cuts

        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with sessions() as db:
                db.add_all([Group(id=1, name="Removed"), Group(id=2, name="Keep"),
                            Panel(id=1, name="Old", type=PanelType.pasarguard, base_url="https://old.invalid"),
                            User(id=1, username="alice"), User(id=2, username="alice_p1"),
                            PanelAccount(id=1, user_id=1, panel_id=1, group_id=1, remote_username="Alice_p1",
                                         remote_id="77", status=PanelAccountStatus.deleted),
                            PanelAccount(id=2, user_id=2, panel_id=1, group_id=2,
                                         remote_username="alice_p1", status=PanelAccountStatus.active)])
                await db.commit()
                for _ in range(2):
                    await orchestrator.clear_group_panel_share_links(db, 1, [1], explicit_unlink=True)
                    await db.commit()
                job = (await db.scalars(select(GroupRemoteCut))).one()
                self.assertEqual(job.account_id, 1)
                job.due = 0
                await db.commit()
            with (patch("app.core.database.AsyncSessionLocal", sessions),
                  patch("app.adapters.factory._build_local") as probe,
                  patch.object(orchestrator, "get_adapter") as adapter):
                self.assertEqual(await drain_group_cuts(), 1)
                probe.assert_not_called()
                adapter.assert_not_called()
        finally:
            await engine.dispose()

    async def test_group_cut_progresses_while_usage_holds_background_slot(self):
        import asyncio
        from app.services.user_cleanup import drain_group_cuts
        from app.models.user import GroupRemoteCut

        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with sessions() as db:
                db.add_all([
                    Group(id=1, name="Removed"),
                    Panel(id=1, name="Old", type=PanelType.pasarguard, base_url="https://old.invalid"),
                    User(id=1, username="alice", used_traffic=50),
                    PanelAccount(id=1, user_id=1, panel_id=1, group_id=1, remote_username="alice",
                                 remote_id="77", used_traffic=50, status=PanelAccountStatus.active),
                ])
                await db.commit()
                await orchestrator.clear_group_panel_share_links(db, 1, [1])
                await db.commit()
            adapter = AsyncMock()
            adapter.probe_group_cut.return_value = AdapterResult(success=True)
            usage_slot = asyncio.Semaphore(0)
            with (
                patch("app.core.database.AsyncSessionLocal", sessions),
                patch("app.core.database.background_db_sem", return_value=usage_slot),
                patch.object(orchestrator, "get_adapter", return_value=adapter),
            ):
                self.assertEqual(await asyncio.wait_for(drain_group_cuts(), 2), 1)
            async with sessions() as db:
                self.assertIsNone(await db.scalar(select(GroupRemoteCut)))
                self.assertEqual((await db.get(User, 1)).used_traffic, 50)
        finally:
            await engine.dispose()
