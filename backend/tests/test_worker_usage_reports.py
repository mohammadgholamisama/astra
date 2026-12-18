import asyncio
import time
from unittest.mock import AsyncMock

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.database import Base
from app.models import Panel, PanelAccount, PanelType, User, UserStatus
from app.models.user import PanelAccountStatus
from app.services.worker_ops import _refresh_report_user_totals
from worker import app as agent


def test_equal_counters_do_not_merge_distinct_accounts():
    meters = agent._canonicalize_meter_map({"1234": 9, "Ali": 9})
    changes = agent._delta_meters(meters, {"absent": 234})
    assert changes == [
        {"remote_username": "1234", "used_traffic": 9},
        {"remote_username": "ali", "used_traffic": 9},
    ]


async def _check_partial_delivery_retains_cold_checkpoint(monkeypatch):
    adapter = AsyncMock()
    monkeypatch.setattr(agent, "_build_adapter", lambda _: adapter)
    monkeypatch.setattr(agent, "_list_usage_map", AsyncMock(return_value=({"ali": 81}, 2000, False)))
    monkeypatch.setattr(agent, "_post_meter_chunks", AsyncMock(side_effect=[0, 1]))
    for attr, value in {
        "_LAST_MAP": {1: {"ali": 41}}, "_COLD_OFFSET": {1: 1000},
        "_LAST_MAP_TS": {}, "_LAST_COLD_TS": {}, "_RECENT_ONLINE": {},
    }.items():
        monkeypatch.setattr(agent, attr, value)
    monkeypatch.setattr(agent, "_persist_meters", lambda *_: None)
    args = dict(pid=1, cold=True, wave_n=1, wall=60, t0=time.monotonic(), deadline=time.monotonic() + 60)
    await agent._collect_one_inner({}, **args)
    assert agent._LAST_MAP[1]["ali"] == 41
    assert agent._COLD_OFFSET[1] == 1000
    await agent._collect_one_inner({}, **args)
    assert agent._LAST_MAP[1]["ali"] == 81
    assert agent._COLD_OFFSET[1] == 2000


async def _check_changed_users_sum_distinct_panels_and_skip_expired():
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as db:
            db.add_all([
                User(id=1, username="alice", status=UserStatus.active),
                User(id=2, username="bob", status=UserStatus.active, expire=int(time.time()) - 1),
                Panel(id=1, name="one", type=PanelType.pasarguard, base_url="https://example.invalid"),
                Panel(id=2, name="two", type=PanelType.pasarguard, base_url="https://example.invalid"),
            ])
            for pid, uid, name, used in (
                (1, 1, "alice", 9_000_000_001),
                (1, 1, "alice", 9_000_000_001),
                (2, 1, "alice", 9_000_000_003),
                (2, 1, "foreign", 9_000_000_005),
                (1, 2, "bob", 10_000_000_001),
            ):
                db.add(PanelAccount(
                    panel_id=pid, user_id=uid, remote_username=name,
                    used_traffic=used, status=PanelAccountStatus.active,
                    applied_coefficient=1,
                ))
            await db.commit()
            assert [u.id for u in await _refresh_report_user_totals(db, {1, 2})] == [1]
            assert (await db.get(User, 1)).used_traffic == 18_000_000_004
            assert (await db.get(User, 2)).used_traffic == 0
    finally:
        await engine.dispose()


def test_partial_delivery_retains_cold_checkpoint(monkeypatch):
    asyncio.run(_check_partial_delivery_retains_cold_checkpoint(monkeypatch))


def test_changed_users_sum_distinct_panels_and_skip_expired():
    asyncio.run(_check_changed_users_sum_distinct_panels_and_skip_expired())


def test_recently_online_targets_are_bounded_and_expire(monkeypatch):
    monkeypatch.setattr(agent, "_RECENT_ONLINE", {})
    now = int(time.time())
    agent._note_recent_online(1, {str(i): now - i for i in range(50)}, now)
    assert list(agent._RECENT_ONLINE[1]) == [str(i) for i in range(32)]
    agent._note_recent_online(1, {"new": now + 121}, now + 121)
    assert agent._RECENT_ONLINE[1] == {"new": now + 121}


def test_recent_create_probes_rotate_and_clear_negative_cache(monkeypatch):
    monkeypatch.setattr(agent, "_RECENT_CREATES", {})
    monkeypatch.setattr(agent, "_USAGE_404", {})
    agent._usage_404_mark(2, "Alice")
    agent._remember_created(2, "Alice")
    assert not agent._usage_404_hit(2, "alice")
    for i in range(13):
        agent._remember_created(2, str(i))
    assert len(agent._recent_create_probes()) == 12
    assert agent._recent_create_probes()[0]["remote_username"] == "11"
    monkeypatch.setattr(agent, "_RECENT_CREATES", {(2, "expired"): 0})
    assert agent._recent_create_probes() == []


def test_new_pasarguard_cut_ignores_negative_usage_cache(monkeypatch):
    from unittest.mock import AsyncMock
    from app.adapters.base import AdapterResult

    adapter = AsyncMock()
    adapter.modify_user.return_value = AdapterResult(success=True)
    monkeypatch.setattr(agent, "_build_adapter", lambda panel: adapter)
    monkeypatch.setattr(agent, "_usage_404_hit", lambda *args: True)
    row = {"panel": {"id": 35, "type": "pasarguard"}, "remote_username": "alice"}
    asyncio.run(agent._handle_kill_user({"user_id": 1, "accounts": [row]}))
    adapter.get_usage.assert_not_awaited()
    adapter.modify_user.assert_awaited_once()
    assert adapter.modify_user.await_args.args[0].status == "disabled"


def test_quota_samples_only_send_matching_successful_reads(monkeypatch):
    from app.adapters.base import AdapterResult
    adapter = AsyncMock()
    async def get(name, *args, **kwargs):
        return AdapterResult(success=True, remote_username="Alice", used_traffic=124)
    adapter.get_usage.side_effect = get
    post = AsyncMock(return_value=1)
    monkeypatch.setattr(agent, "_post_meter_chunks", post)
    start = time.monotonic()
    count = asyncio.run(agent._report_quota_samples(adapter, 54, ["Alice", "Bob"], start, start + 2))
    assert count == 1
    assert post.await_args.kwargs["meters"] == [{"remote_username": "Alice", "used_traffic": 124}]
    assert post.await_args.kwargs["mode"] == "hot"


def test_cleanup_requires_worker_and_verifies_final_read(monkeypatch):
    from unittest.mock import Mock
    from app.adapters import factory
    from app.adapters.base import AdapterResult
    from app.services import worker_client as client

    async def run():
        panel = Panel(id=39, name="Test", type=PanelType.pasarguard,
                      base_url="https://test.invalid", worker_id=5)
        local = Mock(side_effect=AssertionError("master must not construct remote adapter"))
        monkeypatch.setattr(factory, "_build_local", local)
        monkeypatch.setattr(client, "lookup_worker_route", lambda wid: None)
        missing = factory.get_adapter(panel, for_delete=True)
        assert not (await missing.delete_user("alice", "13")).success
        assert not (await missing.probe_group_cut("alice")).success
        panel.worker_id = None
        assert not (await factory.get_adapter(panel, for_delete=True).delete_user("alice")).success
        panel.worker_id = 5
        monkeypatch.setattr(client, "lookup_worker_route", lambda wid: ("https://worker.invalid", ""))
        monkeypatch.setattr(client, "worker_health_cached", lambda wid: (True, ""))
        monkeypatch.setattr(client, "mark_worker_health", lambda *args: None)
        proxy = factory.get_adapter(panel, for_delete=True)
        for error in ("worker HTTP 400", "worker HTTP 404", "worker HTTP 502", "worker unreachable"):
            rpc = AsyncMock(return_value=AdapterResult(success=False, error=error))
            monkeypatch.setattr(client, "exec_on_worker", rpc)
            assert not (await proxy.probe_group_cut("alice")).success
            assert not (await proxy.delete_user("alice", "13")).success
            assert [c.kwargs["op"] for c in rpc.await_args_list] == ["probe_group_cut", "verified_delete_user"]
        monkeypatch.setattr(client, "exec_on_worker", AsyncMock(return_value=AdapterResult(success=True)))
        assert not (await proxy.probe_group_cut("alice")).success

        remote = AsyncMock()
        remote.probe_group_cut.side_effect = [
            AdapterResult(success=True, used_traffic=700, raw={
                "id": 13, "username": "alice", "note": "Astra:alice | private",
                "subscription_url": "private",
            }),
            AdapterResult(success=True),
        ]
        remote.delete_user.return_value = AdapterResult(success=True)
        monkeypatch.setattr(agent, "_build_adapter", lambda _: remote)

        async def rpc(**kwargs):
            assert kwargs["base_url"] == "https://worker.invalid"
            data = await agent.exec_op(agent.ExecBody(
                op=kwargs["op"], panel=client.panel_snapshot(kwargs["panel"]), args=kwargs["args"]
            ))
            assert "private" not in str(data)
            return client._result_from_json(data)

        monkeypatch.setattr(client, "exec_on_worker", rpc)
        meter = await proxy.probe_group_cut("alice")
        assert meter.success and meter.used_traffic == 700 and meter.raw["id"] == 13
        assert (await proxy.delete_user("alice", "13")).success
        absent = await proxy.probe_group_cut("alice")
        assert absent.success and absent.raw is None
        remote.delete_user.assert_awaited_once_with("alice", "13")
        local.assert_not_called()

    asyncio.run(run())


def test_disabled_panel_with_cleanup_can_move_to_healthy_worker(monkeypatch):
    from app.core import database
    from app.models.user import PanelRemoval
    from app.models.worker import WorkerNode
    from app.services import worker_lease as lease

    async def run():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            async with sessions() as db:
                db.add_all([
                    WorkerNode(id=8, name="Healthy", base_url="https://worker.invalid", token_hash="mock"),
                    Panel(id=31, name="Removing", type=PanelType.pasarguard, worker_id=7,
                          base_url="https://test.invalid", is_active=False),
                    Panel(id=32, name="Disabled", type=PanelType.pasarguard, worker_id=7,
                          base_url="https://other.invalid", is_active=False),
                    PanelRemoval(panel_id=31, due=0),
                ])
                await db.commit()
            monkeypatch.setattr(database, "AsyncSessionLocal", sessions)
            monkeypatch.setattr(lease, "_LEASES", {})
            monkeypatch.setattr(lease, "_PUSH_NEEDED", set())
            monkeypatch.setattr(lease, "healthy_worker_ids", lambda: [8])
            monkeypatch.setattr(lease, "_admin_pin_worker", lambda _: None)
            await lease.rebalance_once()
            async with sessions() as db:
                assert (await db.get(Panel, 31)).worker_id == 8
                assert not (await db.get(Panel, 31)).is_active
                assert (await db.get(Panel, 32)).worker_id == 7
        finally:
            await engine.dispose()

    asyncio.run(run())
