"""Astra subscription quality, published hourly by the ping hub."""

import base64
import hashlib
import hmac
import json
import threading
import time
from urllib.parse import parse_qsl, urlsplit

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


def quality_fingerprint(link: str) -> str | None:
    endpoint = extract_link_endpoint(link)
    if not endpoint:
        return None
    key = try_normalize_endpoint(*endpoint, extract_link_match_host(link))
    if not key:
        return None
    host, port, sni = key
    scheme, raw = link.split("://", 1)
    scheme = scheme.lower()
    raw = raw.split("#", 1)[0].strip()
    if scheme == "vmess":
        try:
            options = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        except (ValueError, UnicodeError):
            return None
        if not isinstance(options, dict):
            return None
        transport = options.get("net") or "tcp"
        security = options.get("tls") or "none"
        path = options.get("path") or ""
        public_key = ""
    else:
        query = dict(parse_qsl(raw.partition("?")[2]))
        transport = query.get("type") or "tcp"
        security = query.get("security") or ("tls" if scheme in ("trojan", "hysteria2", "hy2", "tuic") else "none")
        path = query.get("path") or query.get("serviceName") or query.get("service") or ""
        public_key = query.get("pbk") or ""
    traits = json.dumps([scheme, transport, security, path, public_key], separators=(",", ":"), ensure_ascii=True)
    route = hashlib.sha256(traits.encode()).hexdigest()[:20]
    return f"{host.removeprefix('www.')}|{port}|{sni}|{route}"


def quality_score(link: str, scores: dict[str, float]) -> float | None:
    fingerprint = quality_fingerprint(link) if scores else None
    return scores.get(fingerprint) if fingerprint else None


def signed_quality_body(body: bytes, grant: str) -> bytes:
    """Attach a proof of issuance to real endpoints in the v2plus feed only."""
    from app.services.link_remark import is_info_placeholder_link

    secret = get_settings().SUB_QUALITY_SIGNING_KEY.strip().encode()
    scope = grant.split(".", 1)[0]
    lines = base64.b64decode(body).decode("utf-8").splitlines()
    for i, link in enumerate(lines):
        if is_info_placeholder_link(link):
            continue
        fingerprint = quality_fingerprint(link)
        if not fingerprint:
            continue
        digest = hmac.new(secret, f"v2plus-endpoint:{scope}:{fingerprint}".encode(), hashlib.sha256)
        endpoint = base64.urlsafe_b64encode(fingerprint.encode()).decode().rstrip("=")
        separator = "~" if "#" in link else "#~"
        lines[i] = f"{link}{separator}astra-q2.{endpoint}.{digest.hexdigest()[:32]}"
    return base64.b64encode("\n".join(lines).encode())
