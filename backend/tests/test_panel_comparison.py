import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from app.models.panel import PanelType
from app.services import panel_comparison as pc


class ComparisonTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.panel = SimpleNamespace(id=1, type=PanelType.pasarguard,
                                     username="one", base_url="https://example.invalid")
        self.db = MagicMock()
        self.db.get_bind.return_value.dialect.name = "postgresql"
        self.db.execute = AsyncMock()
        self.end = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)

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
