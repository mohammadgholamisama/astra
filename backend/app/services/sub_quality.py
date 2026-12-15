"""Astra subscription quality, published hourly by the ping hub."""

import hashlib
import hmac
import json
import threading
import time
from urllib.parse import urlsplit

from app.core.config import get_settings
from app.core.redis_cache import get_redis
from app.services.config_locations import (
    extract_link_endpoint,
    extract_link_match_host,
    try_normalize_endpoint,
)

_REDIS_KEY = "astra:sub-quality:v1"
_scores: dict[str, float] = {}
_next_read = 0.0
_read_lock = threading.Lock()


def grant_headers(token: str, expires_at: int) -> dict[str, str]:
    settings = get_settings()
    secret = settings.SUB_QUALITY_SIGNING_KEY.strip().encode()
    base = settings.PING_HUB_PUBLIC_URL.strip().rstrip("/")
    try:
        target = urlsplit(base)
        valid_target = target.scheme == "https" and target.hostname and not (
            target.username or target.password or target.query or target.fragment
        )
    except ValueError:
        return {}
    if not secret or not token or not valid_target:
        return {}

    now = int(time.time())
    expiry = min(now + 30 * 86400, expires_at) if expires_at > 0 else now + 30 * 86400
    if expiry <= now:
        return {}
    scope = hmac.new(secret, f"v2plus-scope:{token}".encode(), hashlib.sha256).hexdigest()[:32]
    payload = f"{scope}.{expiry}"
    signature = hmac.new(secret, f"v2plus-grant:{payload}".encode(), hashlib.sha256).hexdigest()
    return {
        "x-astra-quality-url": f"{base}/api/v1/sub-quality",
        "x-astra-quality-grant": f"{payload}.{signature}",
    }


def subscription_quality_scores() -> dict[str, float]:
    """Reuse the hourly snapshot in-process; no Redis lookup per config."""
    global _next_read, _scores
    if time.monotonic() < _next_read or not _read_lock.acquire(blocking=False):
        return _scores
    try:
        if time.monotonic() >= _next_read:
            _next_read = time.monotonic() + 10
            client = get_redis()
            raw = client.get(_REDIS_KEY) if client is not None else None
            data = json.loads(raw) if raw else {}
            _scores = data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - optional Redis; keep subscriptions available
        _scores = {}
    finally:
        _read_lock.release()
    return _scores


def quality_score(link: str, scores: dict[str, float]) -> float | None:
    if not scores:
        return None
    endpoint = extract_link_endpoint(link)
    if not endpoint:
        return None
    key = try_normalize_endpoint(*endpoint, extract_link_match_host(link))
    if not key:
        return None
    host, port, sni = key
    return scores.get(f"{host.removeprefix('www.')}|{port}|{sni}")
