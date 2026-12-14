# V2Box / Happ / v2rayNG often reject the *entire* sub import when one URI is
# absurdly long or uses non-standard encryption= blobs (mlkem… / PQ experiments).
_MAX_VPN_SHARE_URI = 1800


def sanitize_vpn_share_link(text: str) -> str | None:
    """Return a client-safe share URI, or None to drop from VPN feeds."""
    raw = (text or "").strip()
    if not raw:
        return None
    # Status / promo / empty-text rows — keep for apps (host is notice.invalid).
    try:
        from app.services.link_remark import is_info_placeholder_link

        if is_info_placeholder_link(raw) and "notice.invalid" in raw.lower():
            if len(raw) > _MAX_VPN_SHARE_URI:
                return None
            return raw
    except Exception:  # noqa: BLE001
        pass
    low = raw.lower()
    # Strip huge ``extra=`` JSON that blows URI size / breaks OkHttp parsers.
    if "extra=" in low:
        try:
            from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

            frag = ""
            main = raw
            if "#" in raw:
                main, frag = raw.split("#", 1)
            parts = urlsplit(main)
            q = [
                (k, v)
                for k, v in parse_qsl(parts.query, keep_blank_values=True)
                if k.lower() != "extra"
            ]
            main = urlunsplit(
                (parts.scheme, parts.netloc, parts.path, urlencode(q), parts.fragment)
            )
            raw = f"{main}#{frag}" if frag else main
        except Exception:  # noqa: BLE001
            return None
    # Non-standard vless encryption (must be ``none`` for almost all clients).
    if raw.lower().startswith("vless://") and "encryption=" in low:
        try:
            from urllib.parse import parse_qs, urlsplit

            q = parse_qs(urlsplit(raw.split("#", 1)[0]).query)
            enc = (q.get("encryption") or [""])[0].strip().lower()
            if enc and enc not in ("none", "0", "zero"):
                return None
        except Exception:  # noqa: BLE001
            return None
    # Drop clearly broken placeholder hosts that produce dead configs in clients.
    try:
        import ipaddress
        from app.services.config_locations import extract_link_endpoint

        endpoint = extract_link_endpoint(raw)
        if not endpoint:
            return None
        host, _port = endpoint
        if host in {
            "info",
            "localhost",
            "example",
            "example.com",
            "none",
            "null",
            "undefined",
            # Common DNS anycast placeholders that are not real proxy endpoints.
            "1.1.1.1",
            "8.8.8.8",
            "9.9.9.9",
        }:
            return None
        # Hostname must look public-ish: dot name or IP literal.
        try:
            ip = ipaddress.ip_address(host)
            if (
                ip.is_loopback
                or ip.is_private
                or ip.is_multicast
                or ip.is_unspecified
                or ip.is_link_local
                or ip.is_reserved
            ):
                return None
        except ValueError:
            # Non-IP hostname
            if "." not in host:
                return None
    except Exception:
        return None
    return raw
