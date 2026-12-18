from app.services.ping_category_order import DIRECT_SLOT, arrange_subscription_rows
from app.services.sub_quality import quality_fingerprint, subscription_rank_key


def test_hourly_quality_ranks_only_the_users_configs_inside_each_category():
    directs = [
        {"link": f"vless://account@d{i}.example:443?host=edge.example#old", "order_kind": "direct"}
        for i in range(DIRECT_SLOT)
    ]
    tunnel = {"link": "vless://account@t.example:443", "order_kind": "tunnel"}
    scores = {
        quality_fingerprint(directs[1]["link"]): {"ping_ms": 80, "jitter_ms": 45},
        quality_fingerprint(directs[-2]["link"]): {"ping_ms": 81, "jitter_ms": 1},
        quality_fingerprint(directs[-1]["link"]): {"ping_ms": 80, "jitter_ms": 20},
        quality_fingerprint(tunnel["link"]): {"ping_ms": 30, "jitter_ms": 5},
        "another-user.example|443|": {"ping_ms": 1},
    }
    ordered = arrange_subscription_rows(
        directs + [tunnel],
        quality_key=lambda row: subscription_rank_key(row["link"], scores, None),
        leftover_random=False,
    )
    assert ordered[:2] == [directs[-1], directs[1]]
    assert ordered[DIRECT_SLOT] == tunnel
    assert len(ordered) == DIRECT_SLOT + 1


def test_fingerprint_ignores_account_and_remark_but_matches_the_header_host():
    route = quality_fingerprint("vless://user@node.example:443?host=edge.example")
    scores = {route: {"ping_ms": 105, "jitter_ms": 8}}
    assert subscription_rank_key("vless://user@www.node.example:443?host=WWW.edge.example&sni=other.example#a", scores, None) == (1, 105, 8)
    assert subscription_rank_key("vless://other@node.example:443?host=edge.example#renamed", scores, None) == (1, 105, 8)
    assert subscription_rank_key("vless://user@node.example:443?host=other.example", scores, None)[0] == 3
    assert subscription_rank_key("vless://user@node.example:443?host=edge.example&type=ws&path=%2Fa", scores, None)[0] == 3


def test_operator_scores_fall_back_per_route():
    link = "vless://u@node.example:443?host=edge.example"
    route = quality_fingerprint(link)
    scores = {route: {"ping_ms": 180}, f"tci:{route}": {"ping_ms": 65}, f"mci:{route}": {"ping_ms": 230}}
    assert subscription_rank_key(link, scores, "tci")[:2] == (0, 65)
    assert subscription_rank_key(link, scores, "mci")[:2] == (0, 230)
    assert subscription_rank_key(link, scores, "rightel")[:2] == (1, 180)
    assert subscription_rank_key(link, scores, None)[:2] == (1, 180)
    assert subscription_rank_key(link, {}, "tci", fallback_ping=lambda: 220)[:2] == (2, 220)
    assert subscription_rank_key(link, {route: {"ping_ms": 0}}, None)[0] == 4


def test_network_first_slots_and_rotation_without_panel_displacement():
    rows = [
        dict(link=f"vless://u@{kind}{i}.example:443", order_kind=kind,
             panel_id=i, usage_cost=i+1)
        for kind, count in (("direct", 91), ("tunnel", 27), ("gaming", 4))
        for i in range(count)
    ]
    first, second = [quality_fingerprint(r["link"]) for r in rows[89:91]]
    scores = {
        first: {"ping_ms": 10}, second: {"ping_ms": 20},
        "tci:"+first: {"ping_ms": 95}, "rightel:"+second: {"ping_ms": 120},
    }
    def feed(op, avoid=None):
        return arrange_subscription_rows(
            rows, quality_key=lambda r: subscription_rank_key(r["link"], scores, op),
            leftover_avoid=avoid,
        )
    a = feed("tci")
    b = feed("rightel")
    assert a[0] == rows[89] and b[0] == rows[90]
    assert [r["order_kind"] for r in a[:80]] == ["direct"]*60 + ["tunnel"]*18 + ["gaming"]*2
    tail = {r["link"] for r in a[80:]}
    c = feed("tci", tail)
    assert a[:80] == c[:80] and tail.isdisjoint(r["link"] for r in c[80:])
    assert len(set(r["link"] for r in c)) == 100


def test_quality_network_rows_report_last_received_time_and_normalize_tic(monkeypatch):
    import json
    from app.api.config_orders import quality_stats

    class Reports:
        events = [
            ([1, "device", "other", 31, 4, 0, 0, 0, None, 0, 0, 0, "asn", 49666, "TIC"], 190),
            ([1, "device", "rightel", 44, 0, 0, 0, 0, None, 0, 0, 0, "asn"], 180),
            ([1, "device", "other", 10, 0, 0, 0, 0, None, 0, 0, 0, "asn", 49666, "Telecommunication Infrastructure Company"], 170),
        ]

        def zcount(self, *args):
            return len(self.events)

        def zrevrangebyscore(self, *args, **kwargs):
            return [(json.dumps(event), seen) for event, seen in self.events]

        def mget(self, keys):
            return [None for _ in keys]

    monkeypatch.setattr("app.core.redis_cache.get_redis", lambda: Reports())
    rows = quality_stats(page=1)["devices"][0]["network_details"]
    assert rows == [
        {"name": "رایتل", "source": "asn", "samples": 44, "responsive": 0, "last_seen": 180},
        {"name": "شرکت ارتباطات زیرساخت (AS49666)", "source": "asn", "samples": 41, "responsive": 4, "last_seen": 190},
    ]
