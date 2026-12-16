"""Astra subscription quality, published hourly by the ping hub."""

import base64
import hashlib
import hmac
import json
import threading
import time
from collections.abc import Callable
from urllib.parse import parse_qsl, urlsplit

from app.core.config import get_settings
from app.core.redis_cache import get_redis
from app.services.config_locations import (
    extract_link_endpoint,
    extract_link_match_host,
    try_normalize_endpoint,
)

_REDIS_KEY = "astra:sub-quality:rank:v2"
_scores: dict[str, dict[str, float | None]] = {}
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


def subscription_quality_scores() -> dict[str, dict[str, float | None]]:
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


def quality_operator(ip: str | None) -> str | None:
    import ipaddress
    from app.services.iran_operators import _NETS, is_tci_origin

    try:
        addr = ipaddress.ip_address(ip or "")
    except ValueError:
        return None
    if is_tci_origin(ip):
        return "tci"
    matches = [(net.prefixlen, code) for code, nets in _NETS for net in nets if addr in net]
    if not matches:
        return None
    longest = max(matches)[0]
    operators = {code for length, code in matches if length == longest}
    return operators.pop() if len(operators) == 1 else None


def subscription_rank_key(
    link: str,
    scores: dict[str, dict[str, float | None]],
    operator: str | None,
    *,
    fallback_ping: Callable[[], float] | None = None,
) -> tuple[int, float, float]:
    """Rank the relevant ISP first, then compare ping and jitter separately."""
    unknown_jitter = float("inf")
    fp = quality_fingerprint(link) if scores else None
    if fp:
        for tier, key in ((0, f"{operator}:{fp}"), (1, fp)):
            sample = scores.get(key)
            if not isinstance(sample, dict):
                continue
            ping = sample.get("ping_ms")
            if ping == 0:
                return (4, 0, unknown_jitter)
            if isinstance(ping, (int, float)) and 0 < ping < 999999:
                jitter = sample.get("jitter_ms")
                return (
                    tier, ping,
                    jitter if isinstance(jitter, (int, float)) and 0 <= jitter < 999999 else unknown_jitter,
                )
    if fallback_ping is not None:
        ping = fallback_ping()
        if ping and 0 < ping < 999999:
            return (2, ping, unknown_jitter)
    return (3, 0, unknown_jitter)
