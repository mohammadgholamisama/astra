"""Brute-force lockout for admin login."""

from __future__ import annotations

from app.services import login_protect as lp


def test_lock_after_user_failures(monkeypatch):
    monkeypatch.setattr(lp, "_redis", lambda: None)
    with lp._lock:
        lp._mem_fail.clear()
        lp._mem_lock.clear()
        lp._mem_strike.clear()
        lp._mem_rate.clear()

    ip = "203.0.113.10"
    user = "admin_test"
    assert lp.check_login_allowed(ip, user) is None

    block = None
    for _ in range(lp._MAX_FAIL_USER):
        block = lp.register_login_failure(ip, user)
    assert block is not None
    assert block.retry_after >= 60
    assert lp.check_login_allowed(ip, user) is not None

    lp.register_login_success(ip, user)
    assert lp.check_login_allowed(ip, user) is None


def test_rate_limit_per_minute(monkeypatch):
    monkeypatch.setattr(lp, "_redis", lambda: None)
    with lp._lock:
        lp._mem_fail.clear()
        lp._mem_lock.clear()
        lp._mem_strike.clear()
        lp._mem_rate.clear()

    ip = "198.51.100.7"
    last = None
    for _ in range(lp._RATE_PER_MIN + 1):
        last = lp.check_login_allowed(ip, "x")
    assert last is not None
    assert last.reason == "rate"
