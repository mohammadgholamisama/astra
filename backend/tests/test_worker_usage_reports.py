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
