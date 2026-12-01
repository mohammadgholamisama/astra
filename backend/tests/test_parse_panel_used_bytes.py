"""Period meter vs lifetime — renew must go back to 0."""

from __future__ import annotations

from app.adapters.marzban import parse_panel_used_bytes


def test_prefer_period_used_even_when_lifetime_higher():
    raw = {
        "used_traffic": 2_220_752_493,  # ~2 GB current period
        "lifetime_used_traffic": 120_252_847_296,  # ~112 GB since create
        "data_limit_reset_strategy": "no_reset",
    }
    assert parse_panel_used_bytes(raw) == 2_220_752_493


def test_renew_reset_zero_is_honored():
    raw = {
        "used_traffic": 0,
        "lifetime_used_traffic": 120_252_847_296,
        "data_limit_reset_strategy": "no_reset",
    }
    assert parse_panel_used_bytes(raw) == 0


def test_periodic_strategy_uses_period_meter():
    raw = {
        "used_traffic": 5_000,
        "lifetime_used_traffic": 9_000_000,
        "data_limit_reset_strategy": "month",
    }
    assert parse_panel_used_bytes(raw) == 5_000


def test_lifetime_fallback_when_used_missing():
    raw = {"lifetime_used_traffic": 42, "data_limit_reset_strategy": "no_reset"}
    assert parse_panel_used_bytes(raw) == 42
