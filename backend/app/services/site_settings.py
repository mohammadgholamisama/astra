"""Cached runtime overrides for public URLs, brand, and optional links.

Env defaults (SUB_BASE_URL / PANEL_BASE_URL / PANEL_NAME) remain the fallback.
Values are stored in DB and cached in-process for hot path (sub links).
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.site_setting import SiteSetting

logger = logging.getLogger("astra.site_settings")

KEY_SUB_BASE_URL = "sub_base_url"
KEY_PANEL_BASE_URL = "panel_base_url"
KEY_BRAND_NAME = "brand_name"
KEY_LINK_CHANNEL = "link_channel"
KEY_LINK_SUPPORT = "link_support"
KEY_LINK_APP = "link_app"
# Text inside [] on real config remarks: ``#2 [TAG] 3G| name``
KEY_CONFIG_BRAND_TAG = "config_brand_tag"
# Promotional fake configs (after status row in every sub when enabled; max 2)
KEY_PROMO_CONFIG_ENABLED = "promo_config_enabled"
KEY_PROMO_CONFIG_TEXT = "promo_config_text"
KEY_PROMO_CONFIG_TEXT_2 = "promo_config_text_2"
# First sub line (status remark) template + group label
KEY_STATUS_LINE_TEMPLATE = "status_line_template"
KEY_STATUS_PANEL_LABEL = "status_panel_label"
# Iran edge reverse-tunnel vs Cloudflare direct for public sub
KEY_SUB_EDGE_MODE = "sub_edge_mode"
# Config-order: when "1", ignore app ping-rank and keep admin drag order on subs
KEY_CONFIG_ORDER_MANUAL = "config_order_manual"
KEY_CONFIG_ORDER_APP_TESTS = "config_order_app_tests"

_ALLOWED_KEYS = frozenset(
    {
        KEY_SUB_BASE_URL,
        KEY_PANEL_BASE_URL,
        KEY_BRAND_NAME,
        KEY_LINK_CHANNEL,
        KEY_LINK_SUPPORT,
        KEY_LINK_APP,
        KEY_CONFIG_BRAND_TAG,
        KEY_PROMO_CONFIG_ENABLED,
        KEY_PROMO_CONFIG_TEXT,
        KEY_PROMO_CONFIG_TEXT_2,
        KEY_STATUS_LINE_TEMPLATE,
        KEY_STATUS_PANEL_LABEL,
        KEY_SUB_EDGE_MODE,
        KEY_CONFIG_ORDER_MANUAL,
        KEY_CONFIG_ORDER_APP_TESTS,
    }
)

_lock = threading.RLock()
_cache: dict[str, str] = {}
_loaded = False
# Shared across uvicorn workers (3×) so promo/brand edits don't "snap back"
# when the next request hits a worker that still has a stale in-process cache.
_REDIS_BLOB_KEY = b"astra:site_settings:blob"
_REDIS_VER_KEY = b"astra:site_settings:ver"
_local_ver: int = -1

_CTRL = re.compile(r"[\x00-\x1f\x7f]")
_HTML = re.compile(r"[<>\"'`]")
_DOMAIN_RE = re.compile(
    r"^[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    r"(\.[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)+$"
)


def _env_sub_base() -> str:
    return (get_settings().SUB_BASE_URL or "").rstrip("/")


def _env_panel_base() -> str:
    s = get_settings()
    base = (getattr(s, "PANEL_BASE_URL", None) or "").rstrip("/")
    if base:
        return base
    return (s.SUB_BASE_URL or "").rstrip("/")


def _env_brand() -> str:
    return (get_settings().PANEL_NAME or "Astra").strip() or "Astra"


def normalize_public_base_url(raw: str, *, label: str) -> str:
    """Validate and normalize a public http(s) base URL (panel or sub)."""
    url = (raw or "").strip()
    if not url:
        raise ValueError(f"{label} نمی‌تواند خالی باشد")
    if len(url) > 512:
        raise ValueError(f"{label} خیلی طولانی است")
    if any(ch.isspace() for ch in url):
        raise ValueError(f"{label} نباید فاصله داشته باشد")
    if "://" not in url:
        url = "https://" + url
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("فقط http یا https مجاز است")
    if not parsed.netloc or parsed.netloc.startswith("."):
        raise ValueError("دامنه نامعتبر است")
    if "@" in parsed.netloc:
        raise ValueError("یوزر/رمز داخل آدرس مجاز نیست")
    path = (parsed.path or "").rstrip("/")
    if path in ("", "/"):
        path = ""
    if ".." in path or path.lower().startswith("/sub"):
        raise ValueError("مسیر پایه نامعتبر است")
    return f"{parsed.scheme}://{parsed.netloc}{path}".rstrip("/")


def normalize_sub_base_url(raw: str) -> str:
    return normalize_public_base_url(raw, label="آدرس دامنه ساب")


def normalize_panel_base_url(raw: str) -> str:
    return normalize_public_base_url(raw, label="آدرس دامنه پنل")


def normalize_brand_name(raw: str) -> str:
    name = _CTRL.sub("", (raw or "").strip())
    name = _HTML.sub("", name)
    name = re.sub(r"\s+", " ", name).strip()
    if not name:
        raise ValueError("نام برند نمی‌تواند خالی باشد")
    if len(name) > 48:
        raise ValueError("نام برند حداکثر ۴۸ کاراکتر است")
    return name


def normalize_optional_link(raw: str | None, *, label: str) -> str:
    """Optional public URL. Empty clears. Accepts http(s) or @telegram / t.me."""
    url = _CTRL.sub("", (raw or "").strip())
    url = _HTML.sub("", url)
    if not url:
        return ""
    if len(url) > 512:
        raise ValueError(f"{label} خیلی طولانی است")
    if any(ch.isspace() for ch in url):
        raise ValueError(f"{label} نباید فاصله داشته باشد")
    if url.startswith("@"):
        handle = url[1:].lstrip("/")
        if not re.fullmatch(r"[A-Za-z0-9_]{4,64}", handle):
            raise ValueError(f"{label}: آیدی تلگرام نامعتبر است")
        url = f"https://t.me/{handle}"
    elif url.lower().startswith("t.me/") or url.lower().startswith("telegram.me/"):
        url = "https://" + url
    if "://" not in url:
        url = "https://" + url
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"{label}: فقط http یا https مجاز است")
    if not parsed.netloc:
        raise ValueError(f"{label}: آدرس نامعتبر است")
    if "@" in parsed.netloc:
        raise ValueError(f"{label}: یوزر/رمز داخل آدرس مجاز نیست")
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path or ''}".rstrip("/") + (
        f"?{parsed.query}" if parsed.query else ""
    )


def extract_hostname(url: str) -> str:
    raw = (url or "").strip()
    if not raw:
        return ""
    if "://" not in raw:
        raw = "https://" + raw
    host = (urlparse(raw).hostname or "").strip().lower()
    return host


def is_valid_domain(domain: str) -> bool:
    d = (domain or "").strip().lower().rstrip(".")
    if not d or len(d) > 253:
        return False
    return bool(_DOMAIN_RE.match(d))


def _set_cache(data: dict[str, str], *, ver: int | None = None) -> None:
    global _loaded, _local_ver
    with _lock:
        _cache.clear()
        _cache.update(data)
        _loaded = True
        if ver is not None:
            _local_ver = int(ver)


def invalidate_cache() -> None:
    global _loaded, _local_ver
    with _lock:
        _cache.clear()
        _loaded = False
        _local_ver = -1


def _publish_shared_cache(data: dict[str, str]) -> None:
    """Push settings blob + bump version so sibling workers reload."""
    global _local_ver
    try:
        from app.core.redis_cache import get_redis

        client = get_redis()
        if client is None:
            return
        payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        pipe = client.pipeline(transaction=False)
        pipe.set(_REDIS_BLOB_KEY, payload)
        pipe.incr(_REDIS_VER_KEY)
        pipe.expire(_REDIS_BLOB_KEY, 86400 * 7)
        pipe.expire(_REDIS_VER_KEY, 86400 * 7)
        results = pipe.execute()
        ver = int(results[1] or 0)
        with _lock:
            _local_ver = ver
    except Exception as exc:  # noqa: BLE001
        logger.debug("site_settings redis publish failed: %s", exc)


def _pull_shared_cache() -> bool:
    """If another worker published newer settings, adopt them. Return True if local is ready."""
    global _local_ver
    try:
        from app.core.redis_cache import get_redis

        client = get_redis()
        if client is None:
            with _lock:
                return bool(_loaded)
        raw_ver = client.get(_REDIS_VER_KEY)
        ver = int(raw_ver or 0)
        with _lock:
            if _loaded and ver == _local_ver and ver >= 0:
                return True
        raw = client.get(_REDIS_BLOB_KEY)
        if not raw:
            with _lock:
                return bool(_loaded)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            return False
        clean = {str(k): str(v or "") for k, v in data.items() if str(k) in _ALLOWED_KEYS}
        _set_cache(clean, ver=ver)
        return True
    except Exception as exc:  # noqa: BLE001
        logger.debug("site_settings redis pull failed: %s", exc)
        with _lock:
            return bool(_loaded)


def _ensure_cache_hot() -> None:
    """Sync getters: prefer shared redis before trusting empty/stale local."""
    if _pull_shared_cache():
        return


def get_sub_base_url() -> str:
    with _lock:
        if _loaded and KEY_SUB_BASE_URL in _cache and _cache[KEY_SUB_BASE_URL]:
            return _cache[KEY_SUB_BASE_URL].rstrip("/")
    return _env_sub_base()


def get_panel_base_url() -> str:
    with _lock:
        if _loaded and KEY_PANEL_BASE_URL in _cache and _cache[KEY_PANEL_BASE_URL]:
            return _cache[KEY_PANEL_BASE_URL].rstrip("/")
    return _env_panel_base()


def get_brand_name() -> str:
    _ensure_cache_hot()
    with _lock:
        if _loaded and KEY_BRAND_NAME in _cache and _cache[KEY_BRAND_NAME]:
            return _cache[KEY_BRAND_NAME]
    return _env_brand()


def get_link_channel() -> str:
    _ensure_cache_hot()
    with _lock:
        if _loaded:
            return (_cache.get(KEY_LINK_CHANNEL) or "").strip()
    return ""


def get_link_support() -> str:
    with _lock:
        if _loaded:
            return (_cache.get(KEY_LINK_SUPPORT) or "").strip()
    return ""


def get_link_app() -> str:
    with _lock:
        if _loaded:
            return (_cache.get(KEY_LINK_APP) or "").strip()
    return ""


def get_public_links() -> dict[str, str]:
    return {
        "channel": get_link_channel(),
        "support": get_link_support(),
        "app": get_link_app(),
    }


def normalize_config_brand_tag(raw: str | None) -> str:
    """Optional tag inserted in real config remarks (empty = omitted)."""
    tag = _CTRL.sub("", (raw or "").strip())
    tag = _HTML.sub("", tag)
    tag = re.sub(r"\s+", " ", tag).strip()
    if len(tag) > 200:
        raise ValueError("برچسب کانفیگ حداکثر ۲۰۰ کاراکتر است")
    return tag


def normalize_promo_text(raw: str | None) -> str:
    text = _CTRL.sub("", (raw or "").strip())
    text = _HTML.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > 200:
        raise ValueError("متن تبلیغاتی حداکثر ۲۰۰ کاراکتر است")
    return text


_DEFAULT_STATUS_LINE = "✨ {username} - {remain} - {expire} ✨"
_DEFAULT_STATUS_LABEL = "وضعیت"
_STATUS_TEMPLATE_ALLOWED = frozenset(
    {
        "username",
        "user",
        "remain",
        "remain_traffic",
        "used",
        "used_traffic",
        "limit",
        "total",
        "expire",
        "time",
        "days",
        "used_pct",
        "remain_pct",
    }
)


def normalize_status_line_template(raw: str | None) -> str:
    text = _CTRL.sub("", (raw or "").strip())
    text = _HTML.sub("", text)
    text = re.sub(r"[ \t]+", " ", text).strip()
    if len(text) > 200:
        raise ValueError("قالب وضعیت حداکثر ۲۰۰ کاراکتر است")
    if not text:
        return ""
    # Reject obviously broken braces
    if text.count("{") != text.count("}"):
        raise ValueError("آکولادهای قالب وضعیت نامعتبر است")
    for m in re.finditer(r"\{([^{}]+)\}", text):
        key = m.group(1).strip().lower()
        if key and key not in _STATUS_TEMPLATE_ALLOWED:
            raise ValueError(f"متغیر ناشناخته در قالب وضعیت: {{{key}}}")
    return text


def normalize_status_panel_label(raw: str | None) -> str:
    text = _CTRL.sub("", (raw or "").strip())
    text = _HTML.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > 48:
        raise ValueError("برچسب وضعیت حداکثر ۴۸ کاراکتر است")
    return text


def get_config_brand_tag() -> str:
    _ensure_cache_hot()
    with _lock:
        if _loaded:
            return (_cache.get(KEY_CONFIG_BRAND_TAG) or "").strip()
    return ""


def get_promo_config_enabled() -> bool:
    _ensure_cache_hot()
    with _lock:
        if _loaded:
            return (_cache.get(KEY_PROMO_CONFIG_ENABLED) or "").strip() in (
                "1",
                "true",
                "yes",
                "on",
            )
    return False


def get_promo_config_text() -> str:
    _ensure_cache_hot()
    with _lock:
        if _loaded:
            return (_cache.get(KEY_PROMO_CONFIG_TEXT) or "").strip()
    return ""


def get_promo_config_text_2() -> str:
    _ensure_cache_hot()
    with _lock:
        if _loaded:
            return (_cache.get(KEY_PROMO_CONFIG_TEXT_2) or "").strip()
    return ""


def get_promo_config_texts() -> list[str]:
    """Non-empty promo remarks in order (max 2) when master switch is on."""
    return get_promo_config_texts_for_user(include_first=True)


def get_promo_config_texts_for_user(*, include_first: bool = True) -> list[str]:
    """Promo texts for a subscription feed.

    ``include_first=False`` skips settings «تبلیغ اول» (slot 1) but still
    includes «تبلیغ دوم» when set. Master switch still gates both.
    """
    if not get_promo_config_enabled():
        return []
    out: list[str] = []
    if include_first:
        t1 = (get_promo_config_text() or "").strip()
        if t1:
            out.append(t1)
    t2 = (get_promo_config_text_2() or "").strip()
    if t2:
        out.append(t2)
    return out


def get_status_line_template() -> str:
    _ensure_cache_hot()
    with _lock:
        if _loaded:
            text = (_cache.get(KEY_STATUS_LINE_TEMPLATE) or "").strip()
            if text:
                return text
    return _DEFAULT_STATUS_LINE


def get_status_panel_label() -> str:
    _ensure_cache_hot()
    with _lock:
        if _loaded:
            text = (_cache.get(KEY_STATUS_PANEL_LABEL) or "").strip()
            if text:
                return text
    return _DEFAULT_STATUS_LABEL


def get_config_order_manual() -> bool:
    """True = admin drag order locked; app ping-rank must not rewrite subs."""
    _ensure_cache_hot()
    with _lock:
        if _loaded:
            return (_cache.get(KEY_CONFIG_ORDER_MANUAL) or "").strip() in (
                "1",
                "true",
                "yes",
                "on",
            )
    return False


async def set_config_order_manual(db: AsyncSession, enabled: bool) -> bool:
    row = await db.get(SiteSetting, KEY_CONFIG_ORDER_MANUAL)
    want = "1" if enabled else "0"
    if row is None:
        db.add(SiteSetting(key=KEY_CONFIG_ORDER_MANUAL, value=want))
    else:
        row.value = want
    await db.commit()
    await refresh_cache(db)
    return bool(enabled)


def get_config_order_app_tests() -> bool:
    _ensure_cache_hot()
    with _lock:
        return _cache.get(KEY_CONFIG_ORDER_APP_TESTS, "1") != "0"


async def set_config_order_app_tests(db: AsyncSession, enabled: bool) -> None:
    row = await db.get(SiteSetting, KEY_CONFIG_ORDER_APP_TESTS)
    value = "1" if enabled else "0"
    if row is None:
        db.add(SiteSetting(key=KEY_CONFIG_ORDER_APP_TESTS, value=value))
    else:
        row.value = value
    await db.commit()
    await refresh_cache(db)


def ssl_helper_available() -> bool:
    s = get_settings()
    helper = (getattr(s, "ASTRA_HELPER", None) or "").strip()
    if not helper:
        helper = "/usr/local/bin/astra-helper"
    return bool(helper) and os.path.isfile(helper) and os.access(helper, os.X_OK)


def install_domains() -> tuple[str, str]:
    """Panel / sub domains from env (set by install / x-astra)."""
    s = get_settings()
    panel = (os.environ.get("ASTRA_PANEL_DOMAIN") or getattr(s, "ASTRA_PANEL_DOMAIN", "") or "").strip()
    sub = (os.environ.get("ASTRA_SUB_DOMAIN") or getattr(s, "ASTRA_SUB_DOMAIN", "") or "").strip()
    if not panel:
        panel = extract_hostname(get_panel_base_url())
    if not sub:
        sub = extract_hostname(get_sub_base_url())
    return panel, sub


async def refresh_cache(db: AsyncSession) -> None:
    result = await db.execute(
        select(SiteSetting).where(SiteSetting.key.in_(list(_ALLOWED_KEYS)))
    )
    rows = {r.key: (r.value or "") for r in result.scalars().all()}
    _set_cache(rows)
    _publish_shared_cache(dict(rows))


async def ensure_loaded(db: AsyncSession) -> None:
    # Prefer shared redis (sibling worker may have newer promo text).
    if _pull_shared_cache():
        return
    with _lock:
        ready = _loaded
    if not ready:
        await refresh_cache(db)


async def read_settings(db: AsyncSession) -> dict:
    # Always reload from DB for admin UI — never show another worker's stale promo.
    await refresh_cache(db)
    panel_dom, sub_dom = install_domains()
    return {
        "sub_base_url": get_sub_base_url(),
        "panel_base_url": get_panel_base_url(),
        "brand_name": get_brand_name(),
        "link_channel": get_link_channel(),
        "link_support": get_link_support(),
        "link_app": get_link_app(),
        "config_brand_tag": get_config_brand_tag(),
        "promo_config_enabled": get_promo_config_enabled(),
        "promo_config_text": get_promo_config_text(),
        "promo_config_text_2": get_promo_config_text_2(),
        "status_line_template": get_status_line_template(),
        "status_panel_label": get_status_panel_label(),
        "ssl_available": ssl_helper_available(),
        "panel_domain": panel_dom,
        "sub_domain": sub_dom,
        "defaults": {
            "sub_base_url": _env_sub_base(),
            "panel_base_url": _env_panel_base(),
            "brand_name": _env_brand(),
            "link_channel": "",
            "link_support": "",
            "link_app": "",
            "config_brand_tag": "",
            "promo_config_enabled": "0",
            "promo_config_text": "",
            "promo_config_text_2": "",
            "status_line_template": _DEFAULT_STATUS_LINE,
            "status_panel_label": _DEFAULT_STATUS_LABEL,
        },
    }


async def _delete_key(db: AsyncSession, key: str) -> None:
    row = await db.get(SiteSetting, key)
    if row is not None:
        await db.delete(row)


async def _upsert_key(db: AsyncSession, key: str, value: str) -> None:
    if not value:
        await _delete_key(db, key)
        return
    row = await db.get(SiteSetting, key)
    if row is None:
        db.add(SiteSetting(key=key, value=value))
    else:
        row.value = value


async def update_settings(
    db: AsyncSession,
    *,
    sub_base_url: str | None = None,
    panel_base_url: str | None = None,
    brand_name: str | None = None,
    link_channel: str | None = None,
    link_support: str | None = None,
    link_app: str | None = None,
    config_brand_tag: str | None = None,
    promo_config_enabled: bool | None = None,
    promo_config_text: str | None = None,
    promo_config_text_2: str | None = None,
    status_line_template: str | None = None,
    status_panel_label: str | None = None,
    reset_sub_base_url: bool = False,
    reset_panel_base_url: bool = False,
    reset_brand_name: bool = False,
    clear_link_channel: bool = False,
    clear_link_support: bool = False,
    clear_link_app: bool = False,
    clear_config_brand_tag: bool = False,
    clear_promo_config: bool = False,
    reset_status_line: bool = False,
) -> dict:
    if reset_sub_base_url:
        await _delete_key(db, KEY_SUB_BASE_URL)
    elif sub_base_url is not None:
        await _upsert_key(db, KEY_SUB_BASE_URL, normalize_sub_base_url(sub_base_url))

    if reset_panel_base_url:
        await _delete_key(db, KEY_PANEL_BASE_URL)
    elif panel_base_url is not None:
        await _upsert_key(db, KEY_PANEL_BASE_URL, normalize_panel_base_url(panel_base_url))

    if reset_brand_name:
        await _delete_key(db, KEY_BRAND_NAME)
    elif brand_name is not None:
        await _upsert_key(db, KEY_BRAND_NAME, normalize_brand_name(brand_name))

    if clear_link_channel:
        await _delete_key(db, KEY_LINK_CHANNEL)
    elif link_channel is not None:
        await _upsert_key(
            db, KEY_LINK_CHANNEL, normalize_optional_link(link_channel, label="لینک کانال")
        )

    if clear_link_support:
        await _delete_key(db, KEY_LINK_SUPPORT)
    elif link_support is not None:
        await _upsert_key(
            db, KEY_LINK_SUPPORT, normalize_optional_link(link_support, label="لینک پشتیبان")
        )

    if clear_link_app:
        await _delete_key(db, KEY_LINK_APP)
    elif link_app is not None:
        await _upsert_key(
            db, KEY_LINK_APP, normalize_optional_link(link_app, label="لینک دانلود برنامه")
        )

    if clear_config_brand_tag:
        await _delete_key(db, KEY_CONFIG_BRAND_TAG)
    elif config_brand_tag is not None:
        await _upsert_key(
            db, KEY_CONFIG_BRAND_TAG, normalize_config_brand_tag(config_brand_tag)
        )

    if clear_promo_config:
        await _delete_key(db, KEY_PROMO_CONFIG_ENABLED)
        await _delete_key(db, KEY_PROMO_CONFIG_TEXT)
        await _delete_key(db, KEY_PROMO_CONFIG_TEXT_2)
    else:
        if promo_config_enabled is not None:
            await _upsert_key(
                db,
                KEY_PROMO_CONFIG_ENABLED,
                "1" if promo_config_enabled else "0",
            )
        if promo_config_text is not None:
            text = normalize_promo_text(promo_config_text)
            if text:
                await _upsert_key(db, KEY_PROMO_CONFIG_TEXT, text)
            else:
                await _delete_key(db, KEY_PROMO_CONFIG_TEXT)
        if promo_config_text_2 is not None:
            text2 = normalize_promo_text(promo_config_text_2)
            if text2:
                await _upsert_key(db, KEY_PROMO_CONFIG_TEXT_2, text2)
            else:
                await _delete_key(db, KEY_PROMO_CONFIG_TEXT_2)

    if reset_status_line:
        await _delete_key(db, KEY_STATUS_LINE_TEMPLATE)
        await _delete_key(db, KEY_STATUS_PANEL_LABEL)
    else:
        if status_line_template is not None:
            tpl = normalize_status_line_template(status_line_template)
            if tpl and tpl != _DEFAULT_STATUS_LINE:
                await _upsert_key(db, KEY_STATUS_LINE_TEMPLATE, tpl)
            else:
                await _delete_key(db, KEY_STATUS_LINE_TEMPLATE)
        if status_panel_label is not None:
            label = normalize_status_panel_label(status_panel_label)
            if label and label != _DEFAULT_STATUS_LABEL:
                await _upsert_key(db, KEY_STATUS_PANEL_LABEL, label)
            else:
                await _delete_key(db, KEY_STATUS_PANEL_LABEL)

    await db.commit()
    await refresh_cache(db)
    return await read_settings(db)
