"""Brute-force protection for admin login.

Tracks failed attempts by client IP and username (Redis when available,
in-process fallback for single-worker / Redis-down). Progressive lockout
stops password spraying without locking out the real admin forever.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("astra.login_protect")

# Soft window for counting failures
_FAIL_WINDOW_SEC = 15 * 60
# Absolute flood cap (attempts / minute / IP) — before bcrypt
_RATE_PER_MIN = 20
# Failures before lock
_MAX_FAIL_IP = 8
_MAX_FAIL_USER = 5
# Lock durations (seconds) — escalate with repeated lockouts
_LOCK_STEPS = (15 * 60, 30 * 60, 60 * 60, 2 * 60 * 60)
_LOCK_MAX = _LOCK_STEPS[-1]

_REDIS_PREFIX = b"astra:login:"

_lock = threading.RLock()
# key → (count, window_start_mono)
_mem_fail: dict[str, tuple[int, float]] = {}
# key → lock_until_mono
_mem_lock: dict[str, float] = {}
# key → lock_strike (how many times locked recently)
_mem_strike: dict[str, int] = {}
# key → (count, window_start_mono) for per-minute flood
_mem_rate: dict[str, tuple[int, float]] = {}


@dataclass(frozen=True)
class LoginBlock:
    retry_after: int
    reason: str  # "rate" | "lock_ip" | "lock_user"

    @property
    def message(self) -> str:
        mins = max(1, (int(self.retry_after) + 59) // 60)
        if self.reason == "rate":
            return (
                f"تعداد درخواست‌های ورود زیاد است. "
                f"حدود {mins} دقیقه دیگر دوباره تلاش کنید."
            )
        return (
            f"به‌خاطر تلاش‌های ناموفق، ورود موقتاً قفل شد. "
            f"حدود {mins} دقیقه دیگر دوباره تلاش کنید."
        )


def _now() -> float:
    return time.monotonic()


def _unix() -> int:
    return int(time.time())


def _norm_user(username: str | None) -> str:
    return " ".join(str(username or "").split()).strip().lower()[:128]


def _norm_ip(ip: str | None) -> str:
    text = (ip or "").strip().lower()
    if not text or text in ("unknown", "none", "-"):
        return "unknown"
    # strip port / brackets
    if text.startswith("[") and "]" in text:
        text = text[1 : text.index("]")]
    if "%" in text:
        text = text.split("%", 1)[0]
    return text[:64]


def _lock_ttl_for_strike(strike: int) -> int:
    idx = max(0, min(int(strike) - 1, len(_LOCK_STEPS) - 1))
    return int(_LOCK_STEPS[idx])


def _redis():
    try:
        from app.core.redis_cache import get_redis

        return get_redis()
    except Exception:  # noqa: BLE001
        return None


def _rkey(*parts: str) -> bytes:
    return _REDIS_PREFIX + ":".join(parts).encode("utf-8", errors="ignore")


def _mem_prune(now: float) -> None:
    # Drop stale failure windows and expired locks
    dead_fail = [
        k
        for k, (_c, start) in _mem_fail.items()
        if now - start > _FAIL_WINDOW_SEC * 2
    ]
    for k in dead_fail:
        _mem_fail.pop(k, None)
    dead_lock = [k for k, until in _mem_lock.items() if until <= now]
    for k in dead_lock:
        _mem_lock.pop(k, None)
    dead_rate = [
        k for k, (_c, start) in _mem_rate.items() if now - start > 120
    ]
    for k in dead_rate:
        _mem_rate.pop(k, None)


def _mem_rate_hit(ip: str) -> LoginBlock | None:
    now = _now()
    key = f"rate:{ip}"
    with _lock:
        _mem_prune(now)
        count, start = _mem_rate.get(key, (0, now))
        if now - start >= 60:
            count, start = 0, now
        count += 1
        _mem_rate[key] = (count, start)
        if count > _RATE_PER_MIN:
            retry = max(1, int(60 - (now - start)))
            return LoginBlock(retry_after=retry, reason="rate")
    return None


def _mem_lock_check(kind: str, value: str) -> LoginBlock | None:
    now = _now()
    key = f"{kind}:{value}"
    with _lock:
        until = _mem_lock.get(key)
        if until is None:
            return None
        if until <= now:
            _mem_lock.pop(key, None)
            return None
        return LoginBlock(
            retry_after=max(1, int(until - now + 0.999)),
            reason=f"lock_{kind}",
        )


def _mem_fail_bump(kind: str, value: str) -> LoginBlock | None:
    """Increment fail counter; lock when threshold crossed."""
    now = _now()
    key = f"{kind}:{value}"
    max_n = _MAX_FAIL_IP if kind == "ip" else _MAX_FAIL_USER
    with _lock:
        _mem_prune(now)
        count, start = _mem_fail.get(key, (0, now))
        if now - start > _FAIL_WINDOW_SEC:
            count, start = 0, now
        count += 1
        _mem_fail[key] = (count, start)
        if count < max_n:
            return None
        strike = int(_mem_strike.get(key, 0)) + 1
        _mem_strike[key] = strike
        ttl = _lock_ttl_for_strike(strike)
        _mem_lock[key] = now + ttl
        # Reset fail window so unlock starts clean
        _mem_fail.pop(key, None)
        return LoginBlock(retry_after=ttl, reason=f"lock_{kind}")


def _mem_clear(kind: str, value: str) -> None:
    key = f"{kind}:{value}"
    with _lock:
        _mem_fail.pop(key, None)
        _mem_lock.pop(key, None)
        # keep strike briefly so repeated attackers still escalate;
        # decay by not touching it here — cleared after long idle via prune


def _redis_rate_hit(client: Any, ip: str) -> LoginBlock | None:
    key = _rkey("rate", ip)
    try:
        pipe = client.pipeline(transaction=False)
        pipe.incr(key)
        pipe.expire(key, 60)
        count, _ = pipe.execute()
        count = int(count or 0)
        if count > _RATE_PER_MIN:
            ttl = int(client.ttl(key) or 60)
            return LoginBlock(retry_after=max(1, ttl), reason="rate")
    except Exception as exc:  # noqa: BLE001
        logger.debug("login rate redis failed: %s", exc)
    return None


def _redis_lock_check(client: Any, kind: str, value: str) -> LoginBlock | None:
    key = _rkey("lock", kind, value)
    try:
        raw = client.get(key)
        if not raw:
            return None
        try:
            until = int(raw)
        except (TypeError, ValueError):
            ttl = int(client.ttl(key) or 0)
            if ttl <= 0:
                return None
            return LoginBlock(retry_after=ttl, reason=f"lock_{kind}")
        left = until - _unix()
        if left <= 0:
            client.delete(key)
            return None
        return LoginBlock(retry_after=left, reason=f"lock_{kind}")
    except Exception as exc:  # noqa: BLE001
        logger.debug("login lock redis check failed: %s", exc)
        return None


def _redis_fail_bump(client: Any, kind: str, value: str) -> LoginBlock | None:
    fail_key = _rkey("fail", kind, value)
    strike_key = _rkey("strike", kind, value)
    lock_key = _rkey("lock", kind, value)
    max_n = _MAX_FAIL_IP if kind == "ip" else _MAX_FAIL_USER
    try:
        pipe = client.pipeline(transaction=False)
        pipe.incr(fail_key)
        pipe.expire(fail_key, _FAIL_WINDOW_SEC)
        count, _ = pipe.execute()
        count = int(count or 0)
        if count < max_n:
            return None
        strike = int(client.incr(strike_key) or 1)
        client.expire(strike_key, 24 * 60 * 60)
        ttl = _lock_ttl_for_strike(strike)
        until = _unix() + ttl
        client.setex(lock_key, ttl, str(until).encode())
        client.delete(fail_key)
        return LoginBlock(retry_after=ttl, reason=f"lock_{kind}")
    except Exception as exc:  # noqa: BLE001
        logger.debug("login fail redis bump failed: %s", exc)
        return _mem_fail_bump(kind, value)


def _redis_clear(client: Any, kind: str, value: str) -> None:
    try:
        client.delete(
            _rkey("fail", kind, value),
            _rkey("lock", kind, value),
        )
    except Exception:  # noqa: BLE001
        pass


def check_login_allowed(ip: str | None, username: str | None) -> LoginBlock | None:
    """Return a block if this IP/username must wait; else None."""
    nip = _norm_ip(ip)
    nuser = _norm_user(username)
    client = _redis()

    if client is not None:
        blocked = _redis_rate_hit(client, nip)
        if blocked:
            return blocked
        for kind, value in (("ip", nip), ("user", nuser)):
            if not value or value == "unknown":
                continue
            blocked = _redis_lock_check(client, kind, value)
            if blocked:
                return blocked
        return None

    blocked = _mem_rate_hit(nip)
    if blocked:
        return blocked
    for kind, value in (("ip", nip), ("user", nuser)):
        if not value or value == "unknown":
            continue
        blocked = _mem_lock_check(kind, value)
        if blocked:
            return blocked
    return None


def register_login_failure(ip: str | None, username: str | None) -> LoginBlock | None:
    """Record a failed login; may return a new lock."""
    nip = _norm_ip(ip)
    nuser = _norm_user(username)
    client = _redis()
    blocks: list[LoginBlock] = []

    if client is not None:
        if nip and nip != "unknown":
            b = _redis_fail_bump(client, "ip", nip)
            if b:
                blocks.append(b)
        if nuser:
            b = _redis_fail_bump(client, "user", nuser)
            if b:
                blocks.append(b)
    else:
        if nip and nip != "unknown":
            b = _mem_fail_bump("ip", nip)
            if b:
                blocks.append(b)
        if nuser:
            b = _mem_fail_bump("user", nuser)
            if b:
                blocks.append(b)

    if not blocks:
        return None
    # Strongest (longest) lock wins
    return max(blocks, key=lambda x: int(x.retry_after))


def register_login_success(ip: str | None, username: str | None) -> None:
    """Clear failure/lock state after a successful password."""
    nip = _norm_ip(ip)
    nuser = _norm_user(username)
    client = _redis()
    if client is not None:
        if nip and nip != "unknown":
            _redis_clear(client, "ip", nip)
        if nuser:
            _redis_clear(client, "user", nuser)
        return
    if nip and nip != "unknown":
        _mem_clear("ip", nip)
    if nuser:
        _mem_clear("user", nuser)


def client_ip_from_request(request: Any) -> str:
    """Best-effort IP for login abuse tracking."""
    try:
        from app.services.user_analytics import extract_client_ip

        hdrs = {k: v for k, v in request.headers.items()}
        host = request.client.host if getattr(request, "client", None) else None
        return extract_client_ip(hdrs, host) or "unknown"
    except Exception:  # noqa: BLE001
        try:
            return str(request.client.host) if request.client else "unknown"
        except Exception:  # noqa: BLE001
            return "unknown"
