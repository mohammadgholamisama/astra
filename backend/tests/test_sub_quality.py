from app.services.ping_category_order import DIRECT_SLOT, arrange_subscription_rows
from app.services.sub_quality import quality_score


def test_hourly_quality_ranks_only_the_users_configs_inside_each_category():
    directs = [
        {"link": f"vless://account@d{i}.example:443?host=edge.example#old", "order_kind": "direct"}
        for i in range(DIRECT_SLOT)
    ]
    tunnel = {"link": "vless://account@t.example:443", "order_kind": "tunnel"}
    scores = {
        "d1.example|443|edge.example": 500,
        f"d{DIRECT_SLOT-1}.example|443|edge.example": 80,
        "t.example|443|": 30,
        "another-user.example|443|": 1,
    }
    ordered = arrange_subscription_rows(
        directs + [tunnel],
        ping_rank_of=lambda row: quality_score(row["link"], scores),
        leftover_random=False,
    )
    assert ordered[:2] == [directs[-1], directs[1]]
    assert ordered[DIRECT_SLOT] == tunnel
    assert len(ordered) == DIRECT_SLOT + 1


def test_fingerprint_ignores_account_and_remark_but_matches_the_header_host():
    scores = {"node.example|443|edge.example": 105}
    assert quality_score("vless://user@www.node.example:443?host=WWW.edge.example&sni=other.example#a", scores) == 105
    assert quality_score("vless://other@node.example:443?host=edge.example#renamed", scores) == 105
    assert quality_score("vless://user@node.example:443?host=other.example", scores) is None
