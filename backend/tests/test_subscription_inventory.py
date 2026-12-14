import asyncio
import base64
import json
from types import SimpleNamespace
from urllib.parse import urlsplit

from app.api.subscription import (
    _collect_feed_links,
    _emergency_links_from_accounts,
    _encode_feed,
    _sanitize_vpn_share_link,
)
from app.models.user import PanelAccountStatus, UserStatus


def test_full_subscription_keeps_distinct_configs_on_the_same_endpoint():
    links = [
        f"vless://credential-{i}@proxy.example.org:443?security=tls#proxy"
        for i in range(130)
    ]
    account = SimpleNamespace(
        panel_id=1, group_id=1, status=PanelAccountStatus.active, links=links,
        panel=SimpleNamespace(is_active=True, name="Test"),
    )
    user = SimpleNamespace(
        id=1, username="test", status=UserStatus.active, full_subscription=True,
        used_traffic=0, data_limit=0, groups=[], panel_accounts=[account],
    )
    expected = {urlsplit(link).username for link in links}
    for feed in (asyncio.run(_collect_feed_links(user)), _emergency_links_from_accounts(user)):
        clean = [link for row in feed if (link := _sanitize_vpn_share_link(row))]
        text = base64.b64decode(_encode_feed(clean)).decode("utf-8")
        actual = [
            parts.username for link in text.splitlines()
            if (parts := urlsplit(link)).hostname == "proxy.example.org"
        ]
        assert len(actual) == 130
        assert set(actual) == expected


def test_valid_encoded_and_ipv6_links_are_importable():
    vmess = base64.b64encode(json.dumps({
        "add": "proxy.example.org", "port": "443", "id": "test",
    }).encode()).decode()
    ss = base64.urlsafe_b64encode(b"aes-256-gcm:secret@proxy.example.org:443").decode()
    for link in (
        f"vmess://{vmess}",
        f"ss://{ss}",
        "hysteria2://secret@proxy.example.org:443",
        "vless://test@[2606:4700:4700::1112]:443",
    ):
        assert _sanitize_vpn_share_link(link) == link
    assert _sanitize_vpn_share_link("vless://test@[::1]:443") is None


def test_normal_subscription_fills_available_slots_after_filtering():
    links = (
        [f"vless://test@localhost:443#{i}" for i in range(25)]
        + [f"vless://test@proxy-{i}.example.org:443" for i in range(125)]
    )
    account = SimpleNamespace(
        panel_id=1, group_id=1, status=PanelAccountStatus.active, links=links,
        panel=SimpleNamespace(is_active=True, name="Test"),
    )
    user = SimpleNamespace(
        id=1, username="test", status=UserStatus.active, full_subscription=False,
        used_traffic=0, data_limit=0, groups=[], panel_accounts=[account],
    )
    links = asyncio.run(_collect_feed_links(user))
    proxies = [link for link in links if ".example.org" in link]
    assert len(proxies) == 100
    assert all(_sanitize_vpn_share_link(link) == link for link in proxies)
