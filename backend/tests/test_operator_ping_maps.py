"""Per-ISP ping maps for subscription ordering."""

from __future__ import annotations

from app.services import config_orders as order_svc


def test_to_ping_operator_known_and_other():
    assert order_svc.to_ping_operator("mci") == "mci"
    assert order_svc.to_ping_operator("Irancell") == "irancell"
    assert order_svc.to_ping_operator("رایتل") == "rightel"
    assert order_svc.to_ping_operator("other") is None
    assert order_svc.to_ping_operator("") is None
    assert order_svc.to_ping_operator(None) is None


def test_has_operator_order_map_requires_scores(monkeypatch):
    monkeypatch.setattr(order_svc, "_pull_operator_maps_from_redis", lambda: None)
    order_svc._apply_operator_maps({}, {})
    assert order_svc.has_operator_order_map("mci") is False

    ping = {
        "mci": {
            ("a.example", 443, ""): 40.0,
            ("b.example", 443, ""): 55.0,
            ("c.example", 443, ""): 70.0,
        }
    }
    order = {
        "mci": {
            ("a.example", 443, ""): 0,
            ("b.example", 443, ""): 1,
            ("c.example", 443, ""): 2,
        }
    }
    order_svc._apply_operator_maps(ping, order)
    assert order_svc.has_operator_order_map("mci") is True
    assert order_svc.has_operator_order_map("irancell") is False
    assert order_svc.has_operator_order_map("other") is False


def test_link_avg_ping_prefers_operator(monkeypatch):
    monkeypatch.setattr(order_svc, "_pull_operator_maps_from_redis", lambda: None)

    key = ("host.example", 443, "sni.example")
    with order_svc._lock:
        order_svc._order_idx = {key: 0}
        order_svc._ping_avg = {key: 120.0}
        order_svc._operator_ping = {"irancell": {key: 45.0}}
        order_svc._operator_order_idx = {"irancell": {key: 0}}
        order_svc._loaded = True

    link = "vless://uuid@host.example:443?security=tls&sni=sni.example#t"
    assert order_svc.link_avg_ping(link) == 120.0
    assert order_svc.link_avg_ping(link, operator="irancell") == 45.0
    assert order_svc.link_avg_ping(link, operator="mci") == 120.0
