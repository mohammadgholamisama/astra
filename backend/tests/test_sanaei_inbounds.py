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

    async def test_inbounds_usage_map_dedupes_shared_stat_and_sums_distinct_configs(self):
        from app.services import panel_usage_bulk
        from worker import app as worker_app

        inbounds = [
            {
                "id": 1,
                "protocol": "vless",
                "clientStats": [
                    # Global multi-inbound client repeated on inbound 1 and 2 (same id=3366).
                    {"id": 3366, "inboundId": 1, "email": "testupdatemamad", "up": 1_944_960, "down": 192_921_200},
                    # Separate legacy per-inbound traffic rows for same user (different stat ids).
                    {"id": 101, "inboundId": 1, "email": "multi_legacy", "up": 100, "down": 400},
                    # Fork without numeric stat id: mirrored inboundId=1 must dedupe, distinct inboundId=2 must sum.
                    {"id": 0, "inboundId": 1, "email": "mirror_noid", "uuid": "u-1", "up": 10, "down": 90},
                    {"id": 0, "inboundId": 1, "email": "split_noid", "uuid": "u-2", "up": 20, "down": 80},
                    # Group 17 client of a two-group user.
                    {"id": 500, "inboundId": 1, "email": "alice", "up": 1000, "down": 2000},
                ],
                "settings": '{"clients":[{"email":"testupdatemamad","id":"uuid-1","up":999999,"down":999999},{"email":"only_settings","id":"c1","up":70,"down":30}]}',
            },
            {
                "id": 2,
                "protocol": "shadowsocks",
                "clientStats": [
                    # Exact mirror of global client id=3366 (must NOT double count).
                    {"id": 3366, "inboundId": 1, "email": "testupdatemamad", "up": 1_944_960, "down": 192_921_200},
                    # Second distinct stat row for multi_legacy (MUST be summed).
                    {"id": 205, "inboundId": 2, "email": "multi_legacy", "up": 300, "down": 700},
                    # Mirror without stat id (same inboundId=1 -> count once).
                    {"id": 0, "inboundId": 1, "email": "mirror_noid", "uuid": "u-1", "up": 10, "down": 90},
                    # Distinct inbound without stat id (inboundId=2 -> sum).
                    {"id": 0, "inboundId": 2, "email": "split_noid", "uuid": "u-2", "up": 50, "down": 150},
                    # Mirror of alice (Group 17) + separate client alice_g55 (Group 55).
                    {"id": 500, "inboundId": 1, "email": "alice", "up": 1000, "down": 2000},
                    {"id": 501, "inboundId": 2, "email": "alice_g55", "up": 4000, "down": 6000},
                ],
                "settings": '{"clients":[{"email":"only_settings","id":"c2","up":50,"down":150}]}',
            },
        ]

        usage_low = sanaei.sanaei_inbounds_usage_map(inbounds, lowercase_keys=True)
        self.assertEqual(usage_low["testupdatemamad"], 194_866_160)
        self.assertEqual(usage_low["multi_legacy"], 1_500)
        self.assertEqual(usage_low["mirror_noid"], 100)
        self.assertEqual(usage_low["split_noid"], 300)
        self.assertEqual(usage_low["only_settings"], 300)
        self.assertEqual(usage_low["alice"], 3_000)
        self.assertEqual(usage_low["alice_g55"], 10_000)

        # Single-email helper matches map exactly.
        val, _ = sanaei.sanaei_email_usage_from_inbounds(inbounds, "Testupdatemamad")
        self.assertEqual(val, 194_866_160)
        val_multi, _ = sanaei.sanaei_email_usage_from_inbounds(inbounds, "multi_legacy")
        self.assertEqual(val_multi, 1_500)

        # List payload in _sum_up_down also dedupes identical stat ids and sums distinct ones.
        self.assertEqual(
            SanaeiAdapter._sum_up_down([
                {"id": 3366, "up": 10, "down": 20},
                {"id": 3366, "up": 10, "down": 20},
                {"id": 3367, "up": 5, "down": 15},
            ]),
            50,
        )

        # Worker _sanaei_usage_map and master fetch_sanaei_usage_map agree 100%.
        class FakeAd(SanaeiAdapter):
            async def _raw_inbounds_for_usage(self):
                return inbounds

        fake = FakeAd("https://panel.example.invalid", None, None, "tok")
        worker_map = await worker_app._sanaei_usage_map(fake)
        self.assertEqual(worker_map, usage_low)

        panel = Panel(id=35, name="Sanaei", type=PanelType.sanaei, base_url="https://panel.example.invalid")
        with (
            patch.object(panel_usage_bulk, "_worker_owns_bulk", return_value=False),
            patch.object(panel_usage_bulk, "get_adapter", return_value=fake),
        ):
            master_map = await panel_usage_bulk.fetch_sanaei_usage_map(panel)
        self.assertEqual({k.lower(): v for k, v in master_map.items()}, usage_low)

    async def test_multi_group_user_on_same_sanaei_panel_sums_without_interference(self):
        from app.services import panel_usage_bulk

        engine = create_async_engine("sqlite+aiosqlite://")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        async with sessions() as db:
            db.add(Panel(id=35, name="Panel(6)-TunnelV", type=PanelType.sanaei, base_url="https://p.invalid"))
            db.add_all([Group(id=17, name="G17"), Group(id=55, name="G55")])
            db.add_all([
                GroupPanel(group_id=17, panel_id=35, config={"coefficient": 1.66, "inbound_ids": [1, 2]}),
                GroupPanel(group_id=55, panel_id=35, config={"coefficient": 1.0, "inbound_ids": [2]}),
            ])
            db.add_all([
                User(id=1, username="Alice", status=UserStatus.active, data_limit=100_000),
                User(id=2, username="Alice2", status=UserStatus.active, data_limit=100_000),
            ])
            db.add_all([
                UserGroup(user_id=1, group_id=17),
                UserGroup(user_id=1, group_id=55),
                UserGroup(user_id=2, group_id=17),
            ])
            db.add_all([
                PanelAccount(id=11, user_id=1, panel_id=35, group_id=17, remote_username="alice", status=PanelAccountStatus.active),
                PanelAccount(id=12, user_id=1, panel_id=35, group_id=55, remote_username="alice_g55", status=PanelAccountStatus.active),
                PanelAccount(id=13, user_id=2, panel_id=35, group_id=17, remote_username="alice2", status=PanelAccountStatus.active),
            ])
            await db.commit()

        async with sessions() as db:
            dirty = await panel_usage_bulk.apply_usage_map_to_panel(
                db, 35, {"alice": 1_000, "alice_g55": 2_000, "alice2": 500}
            )
            await db.commit()
            self.assertEqual(dirty, {1, 2})
            u1 = await db.get(User, 1)
            u2 = await db.get(User, 2)
            a11 = await db.get(PanelAccount, 11)
            a12 = await db.get(PanelAccount, 12)
            a13 = await db.get(PanelAccount, 13)
            self.assertEqual(a11.used_traffic, 1_000)
            self.assertEqual(a12.used_traffic, 2_000)
            self.assertEqual(a13.used_traffic, 500)
            total1 = await orchestrator.recount_user_used_traffic(db, u1, [a11, a12])
            total2 = await orchestrator.recount_user_used_traffic(db, u2, [a13])
            self.assertEqual(total1, round(1_000 * 1.66) + round(2_000 * 1.0))
            self.assertEqual(total2, round(500 * 1.66))

    async def test_get_usage_and_modify_handle_mixed_case_email(self):
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/secret/")
            calls.append(f"{request.method} {path}")
            if path == "panel/api/clients/traffic/Testupdatemamad":
                return httpx.Response(200, json={"success": True, "msg": "", "obj": None})
            if path == "panel/api/clients/traffic/testupdatemamad":
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "msg": "",
                        "obj": {
                            "id": 3366,
                            "inboundId": 1,
                            "email": "testupdatemamad",
                            "up": 1_944_960,
                            "down": 192_921_200,
                            "expiryTime": 0,
                        },
                    },
                )
            if path == "panel/api/clients/update/Fastt_user62":
                return httpx.Response(404, json={"success": False, "msg": "Something went wrong (record not found)"})
            if path == "panel/api/clients/update/fastt_user62":
                return httpx.Response(200, json={"success": True, "msg": "", "obj": None})
            if path == "panel/api/clients/links/fastt_user62":
                return httpx.Response(200, json={"success": True, "obj": ["vless://x@h:443#fastt_user62"]})
            raise AssertionError(f"unexpected call: {request.method} {path}")

        adapter = _mock_adapter(handler)
        self.addAsyncCleanup(adapter._client.aclose)

        got = await adapter.get_usage("Testupdatemamad", expand_links=False)
        self.assertTrue(got.success, got.error)
        self.assertEqual(got.remote_username, "testupdatemamad")
        self.assertEqual(got.used_traffic, 194_866_160)
        self.assertEqual(
            calls,
            [
                "GET panel/api/clients/traffic/Testupdatemamad",
                "GET panel/api/clients/traffic/testupdatemamad",
            ],
        )

        calls.clear()
        mod = await adapter.modify_user(UserPayload(username="Fastt_user62", data_limit=5000))
        self.assertTrue(mod.success, mod.error)
        self.assertEqual(mod.remote_username, "fastt_user62")
        self.assertEqual(mod.links, ["vless://x@h:443#fastt_user62"])

    async def test_group_scoped_create_refuses_sibling_adoption_and_timeout_skips_alias(self):
        created_names: list[str] = []

        class StubAdapter:
            async def create_user(self, payload: UserPayload):
                created_names.append(payload.username)
                return orchestrator.AdapterResult(
                    success=False, error="Timeout waiting for panel response"
                )

            async def get_usage(self, username: str, expand_links: bool = False):
                return orchestrator.AdapterResult(success=False, error="HTTP 404 Not Found")

        res = await orchestrator.create_user_with_collision_alias(
            StubAdapter(),
            UserPayload(username="slow_user", data_limit=1000),
            astra_username="slow_user",
            panel_id=35,
            max_alias_attempts=2,
        )
        self.assertFalse(res.success)
        # Must NOT mint slow_user_p35 on timeout.
        self.assertEqual(created_names, ["slow_user"])

        # Group-scoped Sanaei create must refuse adopting sibling email "alice".
        def handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path.removeprefix("/secret/")
            if path == "panel/api/clients/add":
                return httpx.Response(
                    400,
                    json={"success": False, "msg": "already in use: alice"},
                )
            raise AssertionError(f"unexpected call: {path}")

        ad = _mock_adapter(handler)
        self.addAsyncCleanup(ad._client.aclose)
        res_grp = await ad.create_user(
            UserPayload(username="alice_g55", data_limit=1000, config={"inbound_ids": [2]})
        )
        self.assertFalse(res_grp.success)
        self.assertIn("alice", res_grp.error or "")
