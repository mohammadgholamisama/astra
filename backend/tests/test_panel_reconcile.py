import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.services.panel_account_comparison import reconcile


class ReconcileTests(unittest.IsolatedAsyncioTestCase):
    async def probe(self, *, key="42", name="alice", rev="10", used=120, duplicate=False):
        account = SimpleNamespace(id=7, rev=rev, uid=1, user_rev="5", username="alice",
                                  remote_username=name, remote_id=key, used_traffic=100)
        db = AsyncMock()
        db.execute.return_value = [account]
        db.scalar.return_value = 20
        rows = [dict(remote_id="42", name=name, used=used)]
        if duplicate:
            rows.append(dict(remote_id="43", name=name, used=999))
        value = await reconcile(db, 4, rows, {7: "10"})
        if value:
            updates = json.loads(db.scalar.await_args.args[1]["updates"])
            self.assertEqual([(x["id"], x["old"], x["used"]) for x in updates], [(7, 100, 120)])
        else:
            db.scalar.assert_not_awaited()
        return value

    async def test_exact_numeric_and_legacy_name(self):
        for key in ("42", "alice"):
            self.assertEqual(await self.probe(key=key), 20)

    async def test_ambiguous_stale_foreign_or_decreasing(self):
        for args in (dict(key=None), dict(key="43"), dict(duplicate=True), dict(name="bob"),
                     dict(rev="11"), dict(used=100), dict(used=0), dict(used=None)):
            self.assertEqual(await self.probe(**args), 0)
