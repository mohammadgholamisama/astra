"""Rewrite share-link remarks / display names for subscription clients."""

from __future__ import annotations

import base64
import json
import re
import time
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

# Client remarks for REAL configs use ASCII digits — Persian digits break some parsers
_FA_TO_EN = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

# Stable fake endpoint — clients SHOW the remark; ping/connect fails on purpose.
# Use RFC 2606 ``.invalid`` (not 127.0.0.1): VPN apps / our feed sanitize drop
# loopback, so status + promo + empty text rows never appeared in app imports.
_NOTICE_HOST = "notice.invalid"
_NOTICE_LINK_BASE = (
    "vless://00000000-0000-0000-0000-000000000001@"
    f"{_NOTICE_HOST}:80"
    "?encryption=none&security=none&type=tcp&headerType=none"
)


def is_info_placeholder_link(link: str) -> bool:
    """True for status / promo / notice rows (display-only, not a real proxy)."""
    low = (link or "").lower()
    if not low:
        return False
    if _NOTICE_HOST in low:
        return True
    # Legacy bases still in old caches / HTML
    return (
        "127.0.0.1" in low
        or "localhost" in low
        or "@[::1]" in low
        or "@0.0.0.0" in low
    )


def to_en_digits(value: object) -> str:
    return str(value).translate(_FA_TO_EN)


def format_bytes_en(n: int) -> str:
    n = max(0, int(n or 0))
    units = [(1024**4, "TB"), (1024**3, "GB"), (1024**2, "MB"), (1024, "KB")]
    for size, label in units:
        if n >= size:
            val = n / size
            text = f"{val:.1f}".rstrip("0").rstrip(".") + f" {label}"
            return text
    return f"{n} B"


def format_bytes_compact(n: int) -> str:
    """Compact remain label for remarks: 3G / 2.5G / 500M / ∞."""
    n = max(0, int(n or 0))
    if n <= 0:
        return "0B"
    units = [(1024**4, "T"), (1024**3, "G"), (1024**2, "M"), (1024, "K")]
    for size, label in units:
        if n >= size:
            val = n / size
            text = f"{val:.1f}".rstrip("0").rstrip(".")
            return f"{text}{label}"
    return f"{n}B"


def remain_badge(used: int, limit: int) -> tuple[str, str]:
    """Return (tag, remain_label) — kept for compatibility."""
    used_i = max(0, int(used or 0))
    limit_i = int(limit or 0)
    if limit_i <= 0:
        return "OK", "∞"
    remain = max(0, limit_i - used_i)
    pct = (remain / limit_i) if limit_i else 0.0
    if pct > 0.5:
        tag = "OK"
    elif pct > 0.2:
        tag = "LOW"
    else:
        tag = "CRIT"
    return tag, format_bytes_compact(remain)


def format_expire_compact(expire: int | None) -> str:
    """Remaining days for status remark: 30d / 0d / ∞."""
    ts = int(expire or 0)
    if ts <= 0:
        return "∞"
    now = int(time.time())
    remain = max(0, ts - now)
    days = remain // 86400
    if days <= 0:
        hours = remain // 3600
        if hours <= 0:
            return "0d"
        return f"{hours}h"
    return f"{days}d"


def sanitize_share_link(link: str) -> str:
    """
    Clean share-link query string for picky V2Ray clients:
    - headerType empty/missing → headerType=none (vless/trojan)
    - drop empty optional params (path=, host=, sid=, fp=, …)
    """
    raw = (link or "").strip()
    if not raw or "://" not in raw:
        return raw

    lower = raw.lower()
    if lower.startswith("vmess://"):
        return raw

    base, hash_sep, frag = raw.partition("#")
    parts = urlsplit(base)
    pairs = parse_qsl(parts.query, keep_blank_values=True)

    cleaned: list[tuple[str, str]] = []
    saw_header_type = False
    for key, val in pairs:
        lk = key.lower()
        v = (val or "").strip()
        if lk == "headertype":
            saw_header_type = True
            cleaned.append((key, v if v else "none"))
            continue
        if not v:
            continue
        cleaned.append((key, v))

    # headerType is for TCP/KCP camouflage — never force it on xhttp/ws/grpc.
    qtype = ""
    for key, val in cleaned:
        if key.lower() == "type":
            qtype = (val or "").strip().lower()
            break
    if (
        lower.startswith(("vless://", "trojan://"))
        and not saw_header_type
        and qtype in ("", "tcp", "kcp", "raw")
    ):
        cleaned.append(("headerType", "none"))

    new_query = urlencode(cleaned, doseq=True)
    new_base = urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, ""))
    if hash_sep:
        return f"{new_base}#{frag}"
    return new_base


def rewrite_link_remark(link: str, remark: str) -> str:
    """Set client-visible name on a share link (fragment / vmess ps).

    Do **not** run ``to_en_digits`` on the whole remark — that would rewrite
    Persian decimals the admin typed in ``config_tag`` (۱.۵ → 1.5). The tag
    must appear exactly as stored; username/remain are already ASCII in
    ``build_config_remark``.
    """
    raw = sanitize_share_link((link or "").strip())
    name = " ".join((remark or "").split()).strip()
    if not raw or not name:
        return raw

    lower = raw.lower()
    if lower.startswith("vmess://"):
        try:
            b64 = raw.split("://", 1)[1]
            pad = "=" * (-len(b64) % 4)
            data = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8", errors="ignore"))
            if not isinstance(data, dict):
                return raw
            data["ps"] = name
            encoded = (
                base64.urlsafe_b64encode(
                    json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                )
                .decode("ascii")
                .rstrip("=")
            )
            return f"vmess://{encoded}"
        except Exception:  # noqa: BLE001
            return raw

    if "://" in raw:
        base, _sep, _frag = raw.partition("#")
        return f"{base}#{quote(name, safe='')}"

    return raw


def link_current_remark(link: str) -> str:
    raw = (link or "").strip()
    if not raw:
        return ""
    lower = raw.lower()
    if lower.startswith("vmess://"):
        try:
            b64 = raw.split("://", 1)[1]
            pad = "=" * (-len(b64) % 4)
            data = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8", errors="ignore"))
            if isinstance(data, dict):
                return str(data.get("ps") or data.get("remark") or "")
        except Exception:  # noqa: BLE001
            return ""
        return ""
    if "#" in raw:
        return unquote(raw.rsplit("#", 1)[-1])
    return ""


# Keep admin group tags readable. Only strip [] / controls that break weak
# clients; do NOT erase تومان/ضریب text the admin typed in Groups.
_TAG_MAX = 80
_REMARK_MAX = 110
# ASCII / Arabic decimal separators used in coefficients (1.5 / ۱.۵ / ۱٫۵)
_DECIMAL_SEPS = frozenset(".,٫")


def build_config_remark(
    *,
    name: str,
    config_id: int,
    used: int = 0,
    limit: int = 0,
    brand_tag: str | None = None,
    location_flag: str | None = None,
) -> str:
    """Real config title:

    - no tag:  ``#02. 2.5G | name``
    - with tag: ``#02. text 2.5G | name``
    - with flag: ``#02. 2.5G | name 🇩🇪``

    Zero-padded ids so VPN apps that sort remarks alphabetically keep the
    same order as the subscription page (``#10`` must not jump before ``#2``).

    brand_tag comes from group/settings; location_flag from host:port map.
    """
    base = " ".join(to_en_digits(name or "").split()).strip() or "config"
    # Keep ASCII-ish username; flag is appended separately after the name
    base = re.sub(r"[^\w\s.\-]+", "", base, flags=re.UNICODE).strip() or "config"
    if len(base) > 28:
        base = base[:28].rstrip()
    # Preserve admin tag text (minus brackets that break some clients)
    tag = _clip_config_tag(brand_tag)
    # Country flag from host:port map (regional-indicator pair, e.g. 🇩🇪)
    flag = re.sub(r"[\x00-\x1f\x7f]", "", str(location_flag or "")).strip()
    if flag and not all(0x1F1E6 <= ord(ch) <= 0x1F1FF for ch in flag):
        flag = "".join(ch for ch in flag if 0x1F1E6 <= ord(ch) <= 0x1F1FF)
    _badge, remain = remain_badge(used, limit)
    cid = max(1, int(config_id))
    # 2-digit pad covers SUB_MAX (99); wider ids still sort correctly (#100).
    cid_s = f"{cid:02d}" if cid < 100 else str(cid)
    name_part = f"{base} {flag}".strip() if flag else base
    if tag:
        remark = f"#{cid_s}. {tag} {remain} | {name_part}"
    else:
        remark = f"#{cid_s}. {remain} | {name_part}"
    remark = " ".join(remark.split()).strip()
    if len(remark) <= _REMARK_MAX:
        return remark
    # Soft trim — keep tag start + username end
    return remark[:_REMARK_MAX].rstrip()


def _is_digit_char(ch: str) -> bool:
    return bool(ch) and (
        ch.isdigit()
        or "\u06f0" <= ch <= "\u06f9"  # ۰-۹
        or "\u0660" <= ch <= "\u0669"  # ٠-٩
    )


def _clip_config_tag(raw: object) -> str:
    """Keep admin tag exactly as typed in Groups (گیگی… / [گیگی…] / …).

    Only strip controls and quotes that break URI fragments. Keep ``[](){}``
    because admins put them in ``config_tag`` on purpose.
    """
    tag = " ".join(str(raw or "").split()).strip()
    if not tag:
        return ""
    # Quotes / angle brackets break weak URI parsers; keep [] () {} for branding
    tag = re.sub(r"[\x00-\x1f\x7f<>\"'`]", "", tag)
    tag = re.sub(r"\s+", " ", tag).strip()
    if len(tag) <= _TAG_MAX:
        return tag
    cut = tag[:_TAG_MAX]
    i = _TAG_MAX
    if cut and cut[-1] in _DECIMAL_SEPS and i < len(tag) and _is_digit_char(tag[i]):
        i += 1
        while i < len(tag) and _is_digit_char(tag[i]) and i < _TAG_MAX + 8:
            i += 1
        cut = tag[:i]
    elif (
        cut
        and _is_digit_char(cut[-1])
        and i < len(tag)
        and tag[i] in _DECIMAL_SEPS
        and i + 1 < len(tag)
        and _is_digit_char(tag[i + 1])
    ):
        i += 2
        while i < len(tag) and _is_digit_char(tag[i]) and i < _TAG_MAX + 8:
            i += 1
        cut = tag[:i]
    if cut and cut[-1] in _DECIMAL_SEPS:
        cut = cut[:-1]
    return cut.rstrip()


def apply_display_name(
    links: list[dict],
    display_name: str | None,
    *,
    used: int = 0,
    limit: int = 0,
    username: str | None = None,
    brand_tag: str | None = None,
    brand_tags_by_panel: dict[int, str] | None = None,
    user_status: str | None = None,
) -> list[dict]:
    """Rename + sanitize REAL configs only — notices / status / promo stay untouched.

    Tag priority per row:
      1) ``row["config_tag"]`` (per-group match from collect_links)
      2) ``brand_tags_by_panel[panel_id]`` (legacy fallback)
      3) global ``brand_tag``
    """
    _ = user_status
    if not links:
        return links

    preferred = (display_name or "").strip() or (username or "").strip()
    real = [r for r in links if r.get("kind") not in ("notice", "status", "promo")]
    special = [r for r in links if r.get("kind") in ("notice", "status", "promo")]
    panel_tags = brand_tags_by_panel or {}
    out: list[dict] = []
    for i, row in enumerate(real):
        link = sanitize_share_link(row.get("link") or "")
        original = link_current_remark(link).strip()
        if " · " in original and preferred:
            original = ""
        name = preferred or original or "config"
        pid = row.get("panel_id")
        try:
            pid_i = int(pid) if pid is not None else 0
        except (TypeError, ValueError):
            pid_i = 0
        raw_tag = row.get("config_tag") if "config_tag" in row else None
        tag = str(raw_tag).strip() if raw_tag else ""
        if not tag:
            got = panel_tags.get(pid_i) if pid_i else None
            tag = str(got).strip() if got else ""
        if not tag:
            tag = brand_tag
        location_flag = None
        try:
            from app.services.config_locations import flag_for_link

            location_flag = flag_for_link(link)
        except Exception:  # noqa: BLE001
            location_flag = None
        remark = build_config_remark(
            name=name,
            config_id=i + 1,
            used=used,
            limit=limit,
            brand_tag=tag,
            location_flag=location_flag,
        )
        new_link = rewrite_link_remark(link, remark)
        out.append({**row, "link": new_link, "remark": remark, "config_id": i + 1})
    # Caller orders specials; keep them as-is
    return special + out


def normalize_notices(raw: list | None, *, max_items: int = 10, max_len: int = 200) -> list[str]:
    """Dedupe / trim notice texts for group storage."""
    out: list[str] = []
    seen: set[str] = set()
    for item in raw or []:
        text = " ".join(str(item or "").split()).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text[:max_len])
        if len(out) >= max_items:
            break
    return out


def build_notice_link(text: str) -> str:
    """Fake share link whose remark is the notice — no usable ping."""
    remark = " ".join((text or "").split()).strip()[:200]
    if not remark:
        return ""
    return f"{_NOTICE_LINK_BASE}#{quote(remark, safe='')}"


DEFAULT_STATUS_LINE_TEMPLATE = "✨ {username} - {remain} - {expire} ✨"
DEFAULT_STATUS_PANEL_LABEL = "وضعیت"

_STATUS_VAR_RE = re.compile(r"\{([a-zA-Z0-9_]+)\}")


def status_template_vars(
    *,
    username: str,
    used: int,
    limit: int,
    expire: int | None,
) -> dict[str, str]:
    """Build placeholders for the customizable status remark line."""
    name = " ".join(to_en_digits(username or "user").split()).strip() or "user"
    name = re.sub(r"[\x00-\x1f\x7f]", "", name)[:32]
    used_i = max(0, int(used or 0))
    lim = int(limit or 0)
    if lim <= 0:
        remain = "∞"
        limit_s = "∞"
        used_pct = "0"
        remain_pct = "100"
    else:
        rem_i = max(0, lim - used_i)
        remain = format_bytes_compact(rem_i)
        limit_s = format_bytes_compact(lim)
        used_pct = str(min(100, int(round((used_i / lim) * 100))))
        remain_pct = str(max(0, min(100, int(round((rem_i / lim) * 100)))))
    used_s = format_bytes_compact(used_i) if used_i > 0 else "0B"
    expire_s = format_expire_compact(expire)
    return {
        "username": name,
        "user": name,
        "remain": remain,
        "remain_traffic": remain,
        "used": used_s,
        "used_traffic": used_s,
        "limit": limit_s,
        "total": limit_s,
        "expire": expire_s,
        "time": expire_s,
        "days": expire_s,
        "used_pct": used_pct,
        "remain_pct": remain_pct,
    }


def render_status_template(template: str | None, variables: dict[str, str]) -> str:
    """Replace ``{var}`` placeholders; unknown keys become empty."""
    raw = (template or "").strip() or DEFAULT_STATUS_LINE_TEMPLATE
    # Accept both {username} and {USERNAME}
    lowered = {str(k).lower(): str(v) for k, v in (variables or {}).items()}
    text = _STATUS_VAR_RE.sub(
        lambda m: lowered.get(m.group(1).lower(), ""),
        raw,
    )
    text = " ".join(to_en_digits(text).split()).strip()
    text = re.sub(r"[\x00-\x1f\x7f]", "", text)
    return text[:200] or DEFAULT_STATUS_LINE_TEMPLATE


def build_status_remark(
    *,
    username: str,
    used: int,
    limit: int,
    expire: int | None,
    template: str | None = None,
) -> str:
    """First sub line — customizable via settings template (live on every refresh)."""
    variables = status_template_vars(
        username=username, used=used, limit=limit, expire=expire
    )
    return render_status_template(template, variables)


def build_status_row(
    *,
    username: str,
    used: int,
    limit: int,
    expire: int | None,
    template: str | None = None,
    panel_label: str | None = None,
    user_status: str | None = None,
) -> dict:
    remark = build_status_remark(
        username=username,
        used=used,
        limit=limit,
        expire=expire,
        template=template,
    )
    link = build_notice_link(remark)
    label = " ".join((panel_label or DEFAULT_STATUS_PANEL_LABEL).split()).strip()
    label = re.sub(r"[\x00-\x1f\x7f]", "", label)[:48] or DEFAULT_STATUS_PANEL_LABEL
    _ = user_status  # callers pass status; notices live in quota_block_notices
    return {
        "link": link,
        "panel": label,
        "panel_id": 0,
        "remark": remark,
        "kind": "status",
    }


def quota_block_notices(user_status: str | None) -> list[dict]:
    """Extra notice rows when Astra quota/time already cut the subscription."""
    st = (user_status or "").strip().lower()
    if st == "limited":
        text = "⛔ حجم اشتراک تمام شده"
    elif st == "expired":
        text = "⛔ اشتراک منقضی شده"
    elif st == "disabled":
        text = "⛔ اشتراک غیرفعال شده"
    else:
        return []
    link = build_notice_link(text)
    if not link:
        return []
    return [
        {
            "link": link,
            "panel": "اطلاع‌رسانی",
            "panel_id": 0,
            "remark": text,
            "kind": "notice",
        }
    ]


_PROMO_TIME_TOKEN = re.compile(r"#\s*Time\b", re.IGNORECASE)


def expand_promo_placeholders(
    text: str, *, updated_at: object | None = None
) -> str:
    """Replace ``#Time`` with Jalali day+month of last sub update (e.g. ۱۴ مرداد)."""
    raw = str(text or "")
    if not raw or "#time" not in raw.lower():
        return raw
    try:
        from app.services.jalali import format_jalali_day_month

        stamp = format_jalali_day_month(updated_at)
    except Exception:  # noqa: BLE001
        stamp = "—"
    return _PROMO_TIME_TOKEN.sub(stamp, raw)


def build_promo_row(
    text: str, *, updated_at: object | None = None
) -> dict | None:
    expanded = expand_promo_placeholders(text, updated_at=updated_at)
    remark = " ".join(str(expanded or "").split()).strip()[:200]
    if not remark:
        return None
    link = build_notice_link(remark)
    if not link:
        return None
    return {
        "link": link,
        "panel": "تبلیغات",
        "panel_id": 0,
        "remark": remark,
        "kind": "promo",
    }


def notice_rows_from_groups(groups: list) -> list[dict]:
    """Build prepended notice configs from user's groups (order preserved, unique)."""
    rows: list[dict] = []
    seen: set[str] = set()
    for group in groups or []:
        if bool(getattr(group, "is_disabled", False)):
            continue
        for raw in getattr(group, "notices", None) or []:
            text = " ".join(str(raw or "").split()).strip()
            if not text or text in seen:
                continue
            seen.add(text)
            link = build_notice_link(text)
            if not link:
                continue
            rows.append(
                {
                    "link": link,
                    "panel": "اطلاع‌رسانی",
                    "panel_id": 0,
                    "remark": text,
                    "kind": "notice",
                }
            )
    return rows
