from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from app.adapters.pasarguard import PasarGuardAdapter
from app.services.orchestrator import _store_remote_identity


class IdentityTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.adapter = PasarGuardAdapter("https://example.invalid", None, None, None)

    def test_numeric_username(self):
        result = self.adapter._from_user_response(
            {"id": 789, "username": "123", "used_traffic": 92}, "123"
        )
        self.assertEqual((result.remote_id, result.used_traffic), ("789", 92))

    def test_alias_change_and_legacy_response(self):
        account = SimpleNamespace(remote_username="a_g13", remote_id="166066")
        _store_remote_identity(account, "a_g13", "a_g13")
        self.assertEqual(account.remote_id, "166066")
        _store_remote_identity(account, "a_p39", None)
        self.assertIsNone(account.remote_id)

    async def test_recycled_id(self):
        client = AsyncMock()
        self.adapter._authed = AsyncMock(return_value=(client, {}))
        data = {"username": "a", "id": 17}
        with patch("app.adapters.marzban.ok_json", return_value=(True, data)):
            self.assertFalse((await self.adapter.get_usage("a", "18", expand_links=False)).success)
        self.assertFalse(self.adapter._from_user_response(data, "b").success)

    async def test_no_write_on_mismatch(self):
        self.adapter._resolve_numeric_user_id = AsyncMock(return_value=None)
        self.adapter._authed = AsyncMock()
        payload = SimpleNamespace(username="a", config={"_remote_id": "18"}, status="active")
        with patch.object(self.adapter, "_want_disabled", return_value=False):
            self.assertFalse((await self.adapter.modify_user(payload)).success)
        self.adapter._authed.assert_not_awaited()
