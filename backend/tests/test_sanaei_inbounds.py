import unittest
from unittest.mock import patch

import httpx
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.adapters import sanaei
from app.adapters.base import UserPayload
from app.adapters.sanaei import SanaeiAdapter
from app.core.database import Base
from app.models import (
    Group,
    GroupPanel,
    Panel,
    PanelAccount,
    PanelAccountStatus,
    PanelType,
    User,
    UserGroup,
    UserStatus,
)
from app.services import orchestrator


def _mock_adapter(handler, *, meta: dict | None = None) -> SanaeiAdapter:
    adapter = SanaeiAdapter(
        base_url="https://panel.example.invalid:55331/secret",
        username="admin",
        password="pw",
        api_token="tok_valid_123456",
        meta=meta or {"inbound_ids": [2]},
    )
    transport = httpx.MockTransport(handler)
    client = httpx.AsyncClient(
        base_url="https://panel.example.invalid:55331/secret/",
        transport=transport,
    )
    adapter._client = client
    return adapter


class SanaeiInboundAndUsageTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        sanaei._INBOUNDS_CACHE.clear()
        sanaei._LIVE_INBOUND_IDS_CACHE.clear()

    def tearDown(self):
        sanaei._INBOUNDS_CACHE.clear()
        sanaei._LIVE_INBOUND_IDS_CACHE.clear()

    async def test_create_drops_deleted_inbound_and_caches_live_ids(self):
        calls: list[tuple[str, str, dict | None]] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/secret/")
            body = None
            if request.content:
                import json

                body = json.loads(request.content.decode("utf-8"))
            calls.append((request.method, path, body))
            if path == "panel/api/clients/add":
                inbounds = (body or {}).get("inboundIds") or []
                if 3 in inbounds:
                    return httpx.Response(
                        404,
                        json={
                            "success": False,
                            "msg": "Something went wrong (inbound 3: record not found)",
                        },
                    )
                if inbounds == [2]:
                    return httpx.Response(200, json={"success": True, "msg": "", "obj": None})
            if path == "panel/api/inbounds/list/slim":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "obj": [
                            {"id": 1, "remark": "1", "protocol": "vless", "port": 443, "enable": True},
                            {"id": 2, "remark": "2", "protocol": "shadowsocks", "port": 555, "enable": True},
                        ],
                    },
                )
            if path.startswith("panel/api/clients/links/"):
                return httpx.Response(
                    200,
                    json={"success": True, "obj": ["ss://abc@example.invalid:555#test"]},
                )
            raise AssertionError(f"unexpected request: {request.method} {path}")

        adapter = _mock_adapter(handler)
        self.addAsyncCleanup(adapter._client.aclose)

        # First create hits missing inbound 3, refreshes /list/slim, and succeeds on [2].
        res1 = await adapter.create_user(
            UserPayload(username="u1", data_limit=1000, config={"inbound_ids": [2, 3]})
        )
        self.assertTrue(res1.success, res1.error)
        self.assertEqual(res1.links, ["ss://abc@example.invalid:555#test"])
        add_calls_1 = [c[2]["inboundIds"] for c in calls if c[1] == "panel/api/clients/add"]
        self.assertEqual(add_calls_1, [[2, 3], [2]])
        # Must NOT attempt cookie login or legacy addClient on JSON business 404.
        self.assertFalse(any(c[1] == "login" or "addClient" in c[1] for c in calls))

        # Second create uses cached live IDs and sends [2] immediately on first try.
        calls.clear()
        res2 = await adapter.create_user(
            UserPayload(username="u2", data_limit=1000, config={"inbound_ids": [2, 3]})
        )
        self.assertTrue(res2.success, res2.error)
        add_calls_2 = [c[2]["inboundIds"] for c in calls if c[1] == "panel/api/clients/add"]
        self.assertEqual(add_calls_2, [[2]])
        self.assertFalse(any("inbounds/list" in c[1] for c in calls))

    async def test_create_fails_fast_when_all_configured_inbounds_missing(self):
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/secret/")
            calls.append(path)
            if path == "panel/api/clients/add":
                return httpx.Response(
                    404,
                    json={
                        "success": False,
                        "msg": "Something went wrong (inbound 3: record not found)",
                    },
                )
            if path == "panel/api/inbounds/list/slim":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "obj": [
                            {"id": 1, "remark": "1", "protocol": "vless", "port": 443, "enable": True},
                            {"id": 2, "remark": "2", "protocol": "shadowsocks", "port": 555, "enable": True},
                        ],
                    },
                )
            raise AssertionError(f"unexpected path: {path}")

        adapter = _mock_adapter(handler)
        self.addAsyncCleanup(adapter._client.aclose)

        res = await adapter.create_user(
            UserPayload(username="u3", data_limit=1000, config={"inbound_ids": [3]})
        )
        self.assertFalse(res.success)
        self.assertIn("اینباند", res.error or "")
        self.assertIn("[1, 2]", res.error or "")
        self.assertEqual(calls, ["panel/api/clients/add", "panel/api/inbounds/list/slim"])

        # Orchestrator must NOT trigger _p35 alias retry on missing inbound errors.
        calls.clear()
        res_orch = await orchestrator.create_user_with_collision_alias(
            adapter,
            UserPayload(username="u3", data_limit=1000, config={"inbound_ids": [3]}),
            astra_username="u3",
            panel_id=35,
            max_alias_attempts=2,
        )
        self.assertFalse(res_orch.success)
        self.assertEqual(calls, [])
        self.assertTrue(orchestrator._is_missing_inbound_err(res_orch.error))
        self.assertFalse(orchestrator._is_not_found_err(res_orch.error))

    async def test_get_usage_treats_null_obj_as_not_found_without_full_scan(self):
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/secret/")
            calls.append(path)
            if path == "panel/api/clients/traffic/missing_user":
                return httpx.Response(200, json={"success": True, "msg": "", "obj": None})
            if path == "panel/api/clients/traffic/existing_user":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "msg": "",
                        "obj": {"id": 10, "email": "existing_user", "up": 120, "down": 380, "expiryTime": 0},
                    },
                )
            raise AssertionError(f"should not call legacy/scan endpoint: {path}")

        adapter = _mock_adapter(handler)
        self.addAsyncCleanup(adapter._client.aclose)

        missing = await adapter.get_usage("missing_user", expand_links=False)
        self.assertFalse(missing.success)
        self.assertEqual(missing.error, "HTTP 404 Not Found")
        self.assertEqual(calls, ["panel/api/clients/traffic/missing_user"])

        calls.clear()
        found = await adapter.get_usage("existing_user", expand_links=False)
        self.assertTrue(found.success)
        self.assertEqual(found.used_traffic, 500)
        self.assertEqual(calls, ["panel/api/clients/traffic/existing_user"])

    async def test_modify_user_record_not_found_skips_legacy_update_loop(self):
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/secret/")
            calls.append(path)
            if path == "panel/api/clients/update/ghost_user":
                return httpx.Response(
                    404,
                    json={"success": False, "msg": "Something went wrong (record not found)"},
                )
            raise AssertionError(f"unexpected call after record not found: {path}")

        adapter = _mock_adapter(handler)
        self.addAsyncCleanup(adapter._client.aclose)

        res = await adapter.modify_user(
            UserPayload(username="ghost_user", data_limit=1000, config={"inbound_ids": [1, 2]})
        )
        self.assertFalse(res.success)
        self.assertIn("record not found", res.error or "")
        self.assertTrue(orchestrator._is_not_found_err(res.error))
        self.assertEqual(calls, ["panel/api/clients/update/ghost_user"])

    async def test_retry_all_recovers_missing_inbound_and_old_error_accounts(self):
        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        async with sessions() as db:
            db.add(
                Panel(
                    id=35,
                    name="Panel(6)-TunnelV",
                    type=PanelType.sanaei,
                    base_url="https://panel.example.invalid:55331/secret",
                    username="admin",
                    password="pw",
                    api_token="tok_valid_123456",
                    meta={"inbound_ids": [2]},
                    is_active=True,
                )
            )
            db.add(Group(id=17, name="Hajmi-Tunnelx1.66"))
            db.add(Group(id=55, name="Tun-Tunnelx1"))
            db.add(GroupPanel(group_id=17, panel_id=35, config={"coefficient": 1.66, "inbound_ids": [1, 2]}))
            db.add(GroupPanel(group_id=55, panel_id=35, config={"coefficient": 1.0, "inbound_ids": [2, 3]}))

            db.add(User(id=1, username="old_err_u", status=UserStatus.active, data_limit=10_000))
            db.add(User(id=2, username="tun_err_u", status=UserStatus.active, data_limit=10_000))
            db.add(UserGroup(user_id=1, group_id=17))
            db.add(UserGroup(user_id=2, group_id=55))
            db.add(
                PanelAccount(
                    id=101,
                    user_id=1,
                    panel_id=35,
                    group_id=17,
                    remote_username="old_err_u",
                    status=PanelAccountStatus.error,
                    error_message="جزئیات فنی: HTTP 403 — توکن مجوز این مسیر را ندارد (scope).",
                )
            )
            db.add(
                PanelAccount(
                    id=102,
                    user_id=2,
                    panel_id=35,
                    group_id=55,
                    remote_username="tun_err_u",
                    status=PanelAccountStatus.error,
                    error_message="جزئیات فنی: Something went wrong (inbound 3: record not found) (HTTP 404)",
                )
            )
            await db.commit()

        created: dict[str, list[int]] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            import json

            path = request.url.path.removeprefix("/secret/")
            body = json.loads(request.content.decode("utf-8")) if request.content else None
            if path == "panel/api/server/status":
                return httpx.Response(200, json={"success": True, "obj": {"cpu": 10}})
            if path == "panel/api/inbounds/list/slim":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "obj": [
                            {"id": 1, "remark": "1", "protocol": "vless", "port": 443, "enable": True},
                            {"id": 2, "remark": "2", "protocol": "shadowsocks", "port": 555, "enable": True},
                        ],
                    },
                )
            if path.startswith("panel/api/clients/update/"):
                return httpx.Response(
                    404,
                    json={"success": False, "msg": "Something went wrong (record not found)"},
                )
            if path.startswith("panel/api/clients/traffic/"):
                return httpx.Response(200, json={"success": True, "msg": "", "obj": None})
            if path == "panel/api/clients/add":
                inbounds = (body or {}).get("inboundIds") or []
                email = ((body or {}).get("client") or {}).get("email") or ""
                if 3 in inbounds:
                    return httpx.Response(
                        404,
                        json={
                            "success": False,
                            "msg": "Something went wrong (inbound 3: record not found)",
                        },
                    )
                created[email] = list(inbounds)
                return httpx.Response(200, json={"success": True, "msg": "", "obj": None})
            if path.startswith("panel/api/clients/links/"):
                email = path.rsplit("/", 1)[-1]
                return httpx.Response(
                    200,
                    json={"success": True, "obj": [f"ss://x@example.invalid:555#{email}"]},
                )
            raise AssertionError(f"unexpected request: {request.method} {path}")

        transport = httpx.MockTransport(handler)

        def make_fake_adapter(panel, **_kwargs):
            ad = SanaeiAdapter(
                base_url=panel.base_url,
                username=panel.username,
                password=panel.password,
                api_token=panel.api_token,
                meta=panel.meta,
            )
            ad._client = httpx.AsyncClient(
                base_url="https://panel.example.invalid:55331/secret/",
                transport=transport,
            )
            return ad

        with patch.object(orchestrator, "get_adapter", side_effect=make_fake_adapter):
            async with sessions() as db:
                stats = await orchestrator.retry_all_failed_accounts(
                    db,
                    account_ids=[101, 102],
                    limit_accounts=80,
                    overall_timeout=60,
                    concurrency=4,
                    per_remote_timeout=15,
                )
                await db.commit()

        self.assertEqual(stats["recovered"], 2)
        self.assertEqual(stats["remaining"], 0)
        self.assertEqual(created, {"old_err_u": [1, 2], "tun_err_u": [2]})

        async with sessions() as db:
            a1 = await db.get(PanelAccount, 101)
            a2 = await db.get(PanelAccount, 102)
            self.assertEqual(a1.status, PanelAccountStatus.active)
            self.assertEqual(a2.status, PanelAccountStatus.active)
            self.assertIsNone(a1.error_message)
            self.assertIsNone(a2.error_message)
            self.assertTrue(a1.links)
            self.assertTrue(a2.links)
