import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from app.models.panel import PanelType
from app.services import panel_comparison as pc
from app.services.panel_account_comparison import apply_window_catchup, hourly_totals


class ComparisonTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.panel = SimpleNamespace(id=1, type=PanelType.pasarguard,
                                     username="one", base_url="https://example.invalid")
        self.db = MagicMock()
        self.db.get_bind.return_value.dialect.name = "postgresql"
        self.db.execute = AsyncMock()
        self.end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)

    async def test_paired_hour_uses_only_catchup_from_before_window(self):
        start = self.end - timedelta(hours=1)
        first = dict(sampled_at=start, remote_total=100, astra_total=20,
                     panel_users=10, remote_count=10, astra_users=10)
        last = dict(first, sampled_at=self.end, previous_at=start,
                    remote_total=122, astra_total=121, compared=10, resets=0,
                    remote_delta=22, raw_delta=101, catchup_bytes=85)
        hours = hourly_totals([last, first])
        result = MagicMock()
        result.all.return_value = [(0, 79, 0, 0, 0)]
        self.db.execute.return_value = result
        await apply_window_catchup(self.db, 1, hours)
        row, = hours
        self.assertEqual((row["paired_remote"], row["paired_astra"], row["catchup"]), (22, 22, 79))

    async def test_post_reset_growth_remains_visible_and_partial(self):
        first = dict(sampled_at=self.end - timedelta(hours=1), remote_total=100,
                     astra_total=100, panel_users=10, remote_count=10, astra_users=10)
        middle = dict(first, sampled_at=self.end - timedelta(minutes=30),
                      previous_at=first["sampled_at"], remote_count=9, compared=8,
                      resets=1, remote_delta=10, raw_delta=10)
        last = dict(middle, sampled_at=self.end, previous_at=middle["sampled_at"],
                    compared=9, remote_count=10, resets=0, remote_delta=60, raw_delta=20)
        hours = hourly_totals([last, middle, first])
        self.db.execute.return_value = MagicMock()
        self.db.execute.return_value.all.return_value = [(0, 0, 5, 35, 0)]
        await apply_window_catchup(self.db, 1, hours)
        row, = hours
        self.assertFalse(row["complete"])
        self.assertEqual(row["missing_remote"], 1)
        self.assertEqual(row["unpaired_astra"], 2)
        self.assertEqual((row["compared_min"], row["compared_max"]), (8, 9))
        self.assertEqual((row["observed_remote"], row["observed_astra"]), (70, 30))
        self.assertEqual((row["paired_remote"], row["paired_astra"]), (30, 30))
        self.assertEqual(row["uncertain_remote"], 35)

    def point(self, hours, remote, raw):
        return dict(sampled_at=self.end - timedelta(hours=hours),
                    identity_key=pc.identity(self.panel) + ":2", remote_bytes=remote,
                    lifetime=remote, raw=raw, weighted=2 * raw, remote_users=25)

    async def compare(self, *rows):
        result = MagicMock()
        result.mappings.return_value.all.return_value = rows
        self.db.execute.return_value = result
        return await pc.detail(self.db, self.panel)

    async def test_gap_is_raw_and_hour_uses_real_samples(self):
        data = await self.compare(self.point(0, 230, 150), self.point(1, 100, 40))
        row = data["windows"][0]
        self.assertEqual((row["remote"], row["raw"], row["weighted"], row["gap"]),
                         (130, 110, 220, 20))
        self.assertEqual(len(data["intervals"]), 1)

    async def test_no_interpolated_hour_after_outage(self):
        data = await self.compare(self.point(0, 200, 190), self.point(3, 100, 70))
        self.assertFalse(data["windows"])
        self.assertFalse(data["intervals"])
        self.assertEqual(data["recent"]["gap"], -20)

    async def test_meter_reset_and_admin_change(self):
        self.assertIsNone((await self.compare(self.point(0, 5, 80),
                                             self.point(1, 100, 60)))["recent"])
        old = self.point(1, 100, 40)
        old["identity_key"] = pc.identity(self.panel) + ":3"
        self.assertIsNone((await self.compare(self.point(0, 150, 80), old))["recent"])
        self.panel.username = "other"
        self.assertIsNone(await self.compare(old))


def test_remote_only_growth_in_postgresql():
    import asyncio
    import json
    import os
    import pytest
    from sqlalchemy.ext.asyncio import create_async_engine
    from app.services.panel_account_comparison import install, _RECORD

    url = os.getenv("ASTRA_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("requires a temporary PostgreSQL database")

    async def check():
        engine = create_async_engine(url)
        try:
            async with engine.connect() as conn:
                run = conn.exec_driver_sql
                await run("CREATE SCHEMA test_panel_meters")
                await run("SET LOCAL search_path = test_panel_meters")
                await run("CREATE TABLE panels(id integer primary key)")
                await run("INSERT INTO panels VALUES(1)")
                await run("CREATE TABLE users(id integer primary key,status text)")
                await run("INSERT INTO users VALUES(1,'active')")
                await run("""CREATE TABLE panel_accounts(id int, user_id int, panel_id int, remote_username text,
                    last_sync_at timestamptz, remote_id text, used_traffic bigint, status text,
                    coeff_anchor_weighted bigint, coeff_anchor_raw bigint, applied_coefficient float)""")
                await run("INSERT INTO panel_accounts VALUES(1,1,1,'one',now(),'1',12,'active',0,0,1)")
                await conn.run_sync(install)
                await conn.run_sync(install)
                now = datetime.now(timezone.utc)
                for i, (name, used) in enumerate([('two', 100), ('two', 150), ('two', 10), ('other', 80)]):
                    ts = now + timedelta(minutes=i*10)
                    rows = [dict(remote_id="1",name="one",used=12+i), dict(remote_id="2",name=name,used=used)]
                    await conn.execute(_RECORD, dict(pid=1, identity="test", started=ts, sampled=ts,
                                                     applied=0, total=2, rows=json.dumps(rows)))
                result = await run("SELECT remote_delta,outside_delta,remote_falls,outside_count FROM astra_account_comparison_runs ORDER BY sampled_at")
                assert result.all() == [(0,None,0,None),(1,50,0,1),(1,0,1,0),(1,0,0,0)]
                await conn.rollback()
        finally:
            await engine.dispose()
    asyncio.run(check())


def test_admin_bounds_and_unmatched_growth():
    from app.services.panel_account_comparison import admin_bounds

    t = datetime.now(timezone.utc)
    first = dict(sampled_at=t, started_at=t, remote_total=100, astra_total=20,
                 panel_users=12, remote_count=12, astra_users=10)
    last = dict(first, sampled_at=t+timedelta(hours=1), previous_at=t,
                started_at=t+timedelta(hours=1), compared=10, resets=0,
                remote_delta=15, raw_delta=15, outside_count=1, outside_delta=6)
    hours = hourly_totals([last, first])
    assert hours[0]["unknown_growth"] == 1
    assert hours[0]["outside_delta"] == 6
    assert not hours[0]["complete"]
    samples = [dict(sampled_at=t+timedelta(minutes=i), identity_key="k:1",
                    remote_bytes=i+10, lifetime=i+100) for i in range(-1, 63, 2)]
    admin_bounds(hours, [first,last], samples, "k")
    assert (hours[0]["admin_min"], hours[0]["admin_max"]) == (58,62)
    samples[10]["remote_bytes"] = 0
    fresh = hourly_totals([last, first])
    admin_bounds(fresh, [first,last], samples, "k")
    assert "admin_min" not in fresh[0]
