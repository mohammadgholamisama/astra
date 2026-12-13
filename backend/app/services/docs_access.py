"""Public API docs + X-Api-Key allowlist.

Admin picks which ``METHOD /path`` entries appear in ``/docs`` / ``openapi.json``.
The same set is the only surface an ``X-Api-Key`` may call — JWT panel login
still has full access.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.site_setting import SiteSetting

logger = logging.getLogger("astra.docs_access")

SETTING_KEY = "docs_api_routes"

# Curated surface for X-Api-Key / shop / bot — only real integration endpoints.
# (title, explain, category, risk, default_for_new_keys)
# Anything outside this set is never grantable to an API key.
API_KEY_SCOPE_META: tuple[tuple[str, str, str, str, str, bool], ...] = (
    (
        "POST /api/user",
        "ساخت کاربر جدید",
        "یوزرنیم، حجم، انقضا و گروه را می‌فرستید؛ روی پنل‌های گروه ساخته می‌شود و لینک ساب برمی‌گردد.",
        "کاربران",
        "write",
        True,
    ),
    (
        "GET /api/user/{username}",
        "خواندن اطلاعات کاربر",
        "وضعیت، حجم مصرفی، انقضا، توکن ساب و وضعیت اکانت روی پنل‌ها را می‌خواند.",
        "کاربران",
        "read",
        True,
    ),
    (
        "PUT /api/user/{username}",
        "ویرایش کاربر",
        "حجم، انقضا، وضعیت، گروه یا نوت کاربر را عوض می‌کند و به پنل‌ها همگام می‌کند.",
        "کاربران",
        "write",
        True,
    ),
    (
        "DELETE /api/user/{username}",
        "حذف کاربر",
        "کاربر را از Astra و پنل‌های ریموت پاک می‌کند. برگشت‌ناپذیر است.",
        "کاربران",
        "danger",
        True,
    ),
    (
        "POST /api/user/{username}/reset",
        "ریست حجم مصرفی",
        "مصرف کاربر را صفر می‌کند (تمدید دوره) و روی پنل‌ها اعمال می‌شود.",
        "کاربران",
        "write",
        True,
    ),
    (
        "POST /api/user/{username}/revoke_sub",
        "تعویض لینک اشتراک",
        "توکن ساب را عوض می‌کند تا لینک قبلی از کار بیفتد و لینک جدید ساخته شود.",
        "کاربران",
        "write",
        True,
    ),
    (
        "POST /api/user/{username}/check-usage",
        "بروزرسانی مصرف از پنل‌ها",
        "مصرف واقعی را از پنل‌ها می‌کشد و در Astra به‌روز می‌کند.",
        "کاربران",
        "write",
        True,
    ),
    (
        "GET /api/v1/users/{username}/sub-updates",
        "لیست آپدیت‌های ساب کاربر",
        "زمان آخرین آپدیت ساب، نام اپ (مثل V2Box) و اینترنت کاربر (مثل ایرانسل) را مثل آمار کاربران برمی‌گرداند.",
        "کاربران",
        "read",
        True,
    ),
    (
        "GET /api/v1/sub/{sub_token}/sub-updates",
        "آپدیت‌های ساب با توکن ساب",
        "همان لیست آپدیت ساب، ولی با توکن ساب یا لینک کامل /sub/… به‌جای یوزرنیم.",
        "کاربران",
        "read",
        True,
    ),
    (
        "GET /api/v1/users/{username}/client-history",
        "پرسشنامه پشتیبانی کاربر (سرویس)",
        "دستگاه‌ها، برنامه‌ها، اینترنت‌ها و تایم‌لاین آپدیت ساب یک کاربر — برای نمایش در پشتیبانی/پیوی پنل دیگر.",
        "کاربران",
        "read",
        True,
    ),
    (
        "GET /api/v1/sub/{sub_token}/client-history",
        "پرسشنامه پشتیبانی با توکن ساب",
        "همان پرسشنامه پشتیبانی، lookup با توکن ساب یا لینک کامل ساب.",
        "کاربران",
        "read",
        True,
    ),
    (
        "GET /api/v1/client-history",
        "پرسشنامه پشتیبانی با سرویس یا ساب",
        "با queryهای username و/یا sub_token تاریخچه دستگاه/اپ/اینترنت را می‌گیرد.",
        "کاربران",
        "read",
        True,
    ),
    (
        "PUT /api/v1/users/{username}/full-subscription",
        "روشن/خاموش ساب کامل کاربر",
        "اگر روشن باشد بعد از ۱۰۰ کانفیگ مرتب‌شده، بقیه کانفیگ‌ها هم در ساب می‌آیند.",
        "کاربران",
        "write",
        True,
    ),
    (
        "GET /api/v1/users/{username}/full-subscription",
        "وضعیت ساب کامل کاربر",
        "می‌گوید ساب کامل برای این کاربر روشن است یا نه.",
        "کاربران",
        "read",
        True,
    ),
    (
        "PUT /api/user/{username}/full-subscription",
        "روشن/خاموش ساب کامل (مسیر پنل)",
        "همان ساب کامل؛ مسیر کوتاه پنل/ربات با body {\"enabled\": true|false}.",
        "کاربران",
        "write",
        True,
    ),
    (
        "GET /api/user/{username}/full-subscription",
        "وضعیت ساب کامل (مسیر پنل)",
        "وضعیت ساب کامل کاربر را برمی‌گرداند.",
        "کاربران",
        "read",
        True,
    ),
    (
        "POST /api/user/{username}/retry",
        "تلاش مجدد پنل‌های خطا",
        "برای همان کاربر، ساخت/همگام‌سازی پنل‌هایی که خطا یا ناقص مانده‌اند را دوباره می‌زند.",
        "کاربران",
        "write",
        True,
    ),
    (
        "POST /api/users/bulk",
        "ساخت دسته‌ای کاربر",
        "چند کاربر را یکجا با پیشوند/تعداد می‌سازد؛ برای فروش عمده یا ربات.",
        "کاربران",
        "write",
        False,
    ),
    (
        "GET /api/v1/group-categories",
        "لیست دسته‌ها و پلن‌ها",
        "دسته‌بندی گروه‌های فروش را با لیست گروه داخل هر دسته برمی‌گرداند — مناسب فروشگاه.",
        "پلن و گروه فروش",
        "read",
        True,
    ),
    (
        "GET /api/v1/groups",
        "لیست همه گروه‌های فروش",
        "همه پلن/گروه‌ها با پنل‌های متصل برای انتخاب هنگام ساخت کاربر.",
        "پلن و گروه فروش",
        "read",
        True,
    ),
    (
        "GET /api/v1/groups/{group_id}",
        "جزئیات یک گروه فروش",
        "اطلاعات یک گروه (حجم پیش‌فرض، پنل‌ها، …) را با شناسه می‌خواند.",
        "پلن و گروه فروش",
        "read",
        True,
    ),
    (
        "GET /api/v1/panels/ping",
        "تست زنده اتصال پنل با نام",
        "زمان پاسخ به میلی‌ثانیه و مسیر آسترا یا ورکر را برمی‌گرداند.",
        "وضعیت پنل",
        "read",
        False,
    ),
    (
        "GET /api/v1/panels/sub-status",
        "وضعیت ساب همه پنل‌ها",
        "سلامت مسیر ساب/اشتراک پنل‌ها را خلاصه می‌کند (مانیتورینگ سبک).",
        "وضعیت پنل",
        "read",
        False,
    ),
    (
        "GET /api/v1/panels/{panel_id}/sub-status",
        "وضعیت ساب یک پنل",
        "وضعیت ساب همان پنل را جداگانه می‌خواند.",
        "وضعیت پنل",
        "read",
        False,
    ),
)

API_KEY_ELIGIBLE_ROUTES: tuple[str, ...] = tuple(row[0] for row in API_KEY_SCOPE_META)
API_KEY_ELIGIBLE_SET: frozenset[str] = frozenset(API_KEY_ELIGIBLE_ROUTES)

# Safe defaults for new API keys / docs (subset of eligible).
DEFAULT_ROUTES: tuple[str, ...] = tuple(
    key for key, _t, _e, _c, _r, is_default in API_KEY_SCOPE_META if is_default
)

# Always denied for X-Api-Key — even if mistakenly enabled in docs or key scopes.
# Prevents privilege escalation / panel takeover via a leaked bot key.
API_KEY_HARD_DENY_PREFIXES: tuple[str, ...] = (
    "/api/admin/api-keys",
    "/api/admin/docs-access",
    "/api/admin/token",
    "/api/admin/settings",
    "/api/admin/backup",
    "/api/admin/update",
    "/api/admin/workers",
    "/api/admin/sub-cluster",
    "/api/admin/host",
    "/api/admin/password",
    "/api/admin/change-password",
    "/api/panel",
    "/api/admin/panels",
    "/api/group",
    "/api/admin/groups",
)

_lock = threading.RLock()
_cache_routes: list[str] | None = None
_compiled: list[tuple[str, re.Pattern[str]]] | None = None


def route_key(method: str, path: str) -> str:
    m = (method or "").strip().upper()
    p = (path or "").strip()
    if not p.startswith("/"):
        p = "/" + p
    # Collapse FastAPI duplicate slash / trailing slash noise
    p = re.sub(r"/{2,}", "/", p)
    if len(p) > 1 and p.endswith("/"):
        p = p[:-1]
    return f"{m} {p}"


def _compile_one(path_template: str) -> re.Pattern[str]:
    """``/api/user/{username}`` → regex matching concrete paths."""
    parts: list[str] = []
    for seg in path_template.strip("/").split("/"):
        if seg.startswith("{") and seg.endswith("}"):
            parts.append(r"[^/]+")
        else:
            parts.append(re.escape(seg))
    return re.compile("^/" + "/".join(parts) + "/?$")


def _set_cache(routes: list[str]) -> None:
    global _cache_routes, _compiled
    cleaned = sorted({route_key(*r.split(" ", 1)) for r in routes if " " in r})
    with _lock:
        _cache_routes = cleaned
        _compiled = []
        for key in cleaned:
            method, path = key.split(" ", 1)
            _compiled.append((method, _compile_one(path)))


def invalidate_cache() -> None:
    global _cache_routes, _compiled
    with _lock:
        _cache_routes = None
        _compiled = None
    # Drop FastAPI openapi memo so next /docs rebuilds filtered schema.
    try:
        from app import main as app_main

        app_main._openapi_schema_fa = None  # type: ignore[attr-defined]
        if getattr(app_main, "app", None) is not None:
            app_main.app.openapi_schema = None
    except Exception:  # noqa: BLE001
        logger.debug("openapi cache clear soft-fail", exc_info=True)


def get_cached_routes() -> list[str]:
    with _lock:
        if _cache_routes is not None:
            return list(_cache_routes)
    return list(DEFAULT_ROUTES)


async def load_routes(db: AsyncSession) -> list[str]:
    row = (
        await db.execute(select(SiteSetting).where(SiteSetting.key == SETTING_KEY))
    ).scalar_one_or_none()
    if row is None or not (row.value or "").strip():
        # Persist defaults once so /docs + API-key scope are explicit in DB.
        routes = list(DEFAULT_ROUTES)
        blob = json.dumps(routes, ensure_ascii=False)
        if row is None:
            db.add(SiteSetting(key=SETTING_KEY, value=blob))
        else:
            row.value = blob
        try:
            await db.commit()
        except Exception:  # noqa: BLE001
            await db.rollback()
        _set_cache(routes)
        return routes
    try:
        data = json.loads(row.value)
        if not isinstance(data, list):
            raise ValueError("not a list")
        routes = [route_key(*str(x).split(" ", 1)) for x in data if " " in str(x)]
    except Exception:  # noqa: BLE001
        logger.warning("docs_api_routes corrupt — using defaults")
        routes = list(DEFAULT_ROUTES)
    # Soft-merge newly shipped DEFAULT_ROUTES so shop keys keep working
    # after upgrades without forcing admins to re-open docs access.
    missing_defaults = [r for r in DEFAULT_ROUTES if r not in routes]
    if missing_defaults:
        routes = sorted({*routes, *missing_defaults})
        try:
            row.value = json.dumps(routes, ensure_ascii=False)
            await db.commit()
        except Exception:  # noqa: BLE001
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
    _set_cache(routes)
    return routes


async def save_routes(db: AsyncSession, routes: list[str]) -> list[str]:
    cleaned = sorted({route_key(*str(x).split(" ", 1)) for x in routes if " " in str(x)})
    row = (
        await db.execute(select(SiteSetting).where(SiteSetting.key == SETTING_KEY))
    ).scalar_one_or_none()
    blob = json.dumps(cleaned, ensure_ascii=False)
    if row is None:
        db.add(SiteSetting(key=SETTING_KEY, value=blob))
    else:
        row.value = blob
    await db.commit()
    _set_cache(cleaned)
    invalidate_cache()
    _set_cache(cleaned)  # invalidate cleared memo; restore routes cache
    return cleaned


def ensure_cache_from_defaults() -> None:
    with _lock:
        if _cache_routes is None:
            _set_cache(list(DEFAULT_ROUTES))


def api_key_path_hard_denied(path: str) -> bool:
    """True for privilege-sensitive admin paths — never callable via X-Api-Key."""
    p = path or "/"
    if len(p) > 1 and p.endswith("/"):
        p = p[:-1]
    for prefix in API_KEY_HARD_DENY_PREFIXES:
        if p == prefix or p.startswith(prefix + "/"):
            return True
    return False


def _match_compiled(
    compiled: list[tuple[str, re.Pattern[str]]], method: str, path: str
) -> bool:
    m = (method or "").upper()
    p = path or "/"
    if len(p) > 1 and p.endswith("/"):
        p = p[:-1]
    for meth, rx in compiled:
        if meth == m and rx.match(p):
            return True
    return False


_ELIGIBLE_COMPILED: list[tuple[str, re.Pattern[str]]] | None = None


def _eligible_compiled() -> list[tuple[str, re.Pattern[str]]]:
    global _ELIGIBLE_COMPILED
    if _ELIGIBLE_COMPILED is None:
        _ELIGIBLE_COMPILED = compile_route_keys(list(API_KEY_ELIGIBLE_ROUTES))
    return _ELIGIBLE_COMPILED


def is_api_key_route_eligible(method: str, path: str) -> bool:
    """Only curated shop/bot endpoints may ever be called with X-Api-Key."""
    if api_key_path_hard_denied(path):
        return False
    return _match_compiled(_eligible_compiled(), method, path)


def is_route_allowed(method: str, path: str) -> bool:
    """Whether METHOD + concrete path is in the public docs allowlist."""
    if api_key_path_hard_denied(path):
        return False
    ensure_cache_from_defaults()
    with _lock:
        compiled = list(_compiled or [])
    return _match_compiled(compiled, method, path)


def compile_route_keys(routes: list[str]) -> list[tuple[str, re.Pattern[str]]]:
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for key in routes:
        if " " not in key:
            continue
        method, path = key.split(" ", 1)
        compiled.append((method.upper(), _compile_one(path)))
    return compiled


def sanitize_key_allowed_routes(
    requested: list[str] | None,
    *,
    docs_enabled: list[str] | None = None,
    default_if_none: bool = True,
) -> list[str]:
    """Normalize key scopes: eligible ∩ docs ∩ hard-deny stripped.

    ``None`` + ``default_if_none`` → shop/bot DEFAULT_ROUTES (new keys).
    ``None`` + not default → sentinel inherit (caller keeps NULL in DB).
    ``[]`` → empty (deny all).
    """
    if requested is None:
        if not default_if_none:
            return []  # signal unused; caller handles inherit
        base = list(DEFAULT_ROUTES)
    else:
        base = [
            route_key(*str(x).split(" ", 1))
            for x in requested
            if " " in str(x)
        ]
    ceiling = set(docs_enabled if docs_enabled is not None else get_cached_routes())
    out: list[str] = []
    seen: set[str] = set()
    for key in base:
        method, _, path = key.partition(" ")
        if api_key_path_hard_denied(path):
            continue
        if key not in API_KEY_ELIGIBLE_SET:
            continue
        if key not in ceiling:
            continue
        if key in seen:
            continue
        seen.add(key)
        out.append(key)
    return sorted(out)


def effective_routes_for_key(
    allowed_routes: list[str] | None,
    docs_enabled: list[str],
) -> list[str]:
    """Resolve what a key can actually call right now."""
    if allowed_routes is None:
        # Legacy inherit: curated eligible ∩ current docs (never full admin surface).
        return sanitize_key_allowed_routes(
            list(API_KEY_ELIGIBLE_ROUTES),
            docs_enabled=docs_enabled,
            default_if_none=False,
        )
    return sanitize_key_allowed_routes(
        list(allowed_routes),
        docs_enabled=docs_enabled,
        default_if_none=False,
    )


def is_route_allowed_for_key(
    allowed_routes: list[str] | None,
    method: str,
    path: str,
) -> bool:
    """Per-key check after hard-deny + eligible + docs already passed.

    ``None`` (legacy) → allow any eligible+docs-enabled route.
    ``[]`` → deny all.
    else → must match an explicit key scope template.
    """
    if api_key_path_hard_denied(path):
        return False
    if not is_api_key_route_eligible(method, path):
        return False
    if allowed_routes is None:
        return True
    if not allowed_routes:
        return False
    compiled = compile_route_keys(list(allowed_routes))
    return _match_compiled(compiled, method, path)


def api_key_scope_catalog_rows(
    *,
    docs_enabled: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Fixed curated list for the API-keys permission picker (no extras)."""
    enabled = docs_enabled if docs_enabled is not None else set(get_cached_routes())
    rows: list[dict[str, Any]] = []
    for key, title, explain, category, risk, is_default in API_KEY_SCOPE_META:
        method, _, path = key.partition(" ")
        rows.append(
            {
                "key": key,
                "method": method,
                "path": path,
                "summary": title,
                "explain": explain,
                "category": category,
                "risk": risk,
                "default": bool(is_default),
                "docs_enabled": key in enabled,
            }
        )
    return rows


async def ensure_docs_includes_routes(
    db: AsyncSession,
    routes: list[str],
) -> list[str]:
    """Union eligible granted scopes into docs allowlist so runtime deny stays consistent."""
    wanted = [
        k
        for k in routes
        if k in API_KEY_ELIGIBLE_SET and " " in k
    ]
    if not wanted:
        return await load_routes(db)
    current = await load_routes(db)
    merged = sorted(set(current) | set(wanted))
    if merged == sorted(current):
        return current
    return await save_routes(db, merged)


def scope_mode_for(allowed_routes: list[str] | None) -> str:
    if allowed_routes is None:
        return "inherit_docs"
    if not allowed_routes:
        return "empty"
    if sorted(allowed_routes) == sorted(DEFAULT_ROUTES):
        return "defaults"
    return "custom"


def filter_openapi_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Keep only allowlisted paths/methods in an OpenAPI 3 schema."""
    ensure_cache_from_defaults()
    allowed = set(get_cached_routes())
    paths = schema.get("paths") or {}
    new_paths: dict[str, Any] = {}
    used_tags: set[str] = set()
    for path, item in paths.items():
        if not isinstance(item, dict):
            continue
        kept: dict[str, Any] = {}
        for method, op in item.items():
            if method.startswith("x-") or not isinstance(op, dict):
                # keep path-level params etc. only if something remains
                if method in ("parameters", "summary", "description", "servers"):
                    continue
                continue
            key = route_key(method, path)
            if key not in allowed:
                continue
            kept[method] = op
            for t in op.get("tags") or []:
                used_tags.add(str(t))
        if kept:
            # copy path-level parameters if present
            if "parameters" in item:
                kept["parameters"] = item["parameters"]
            new_paths[path] = kept
    out = dict(schema)
    out["paths"] = new_paths
    tags = schema.get("tags")
    if isinstance(tags, list):
        out["tags"] = [t for t in tags if isinstance(t, dict) and t.get("name") in used_tags]
    # Trim unused component noise lightly — leave components intact for $ref safety
    info = dict(out.get("info") or {})
    info["description"] = (
        (info.get("description") or "")
        + "\n\n---\n**توجه:** فقط endpointهایی که ادمین در «دسترسی مستندات API» "
        "فعال کرده اینجا دیده می‌شوند. کلید `X-Api-Key` هم فقط همین‌ها را می‌تواند صدا بزند."
    )
    out["info"] = info
    return out


def _category_for(path: str) -> str:
    p = path or ""
    if (
        p.startswith("/api/v1/groups")
        or p.startswith("/api/v1/group-categories")
        or p.startswith("/api/group")
    ):
        return "گروه‌ها و پلن فروش"
    if p.startswith("/api/v1/panel") or p.startswith("/api/admin/panels") or p.startswith("/api/panel"):
        return "پنل‌ها و نودها"
    if p.startswith("/api/user_template"):
        return "قالب ساخت کاربر"
    if (
        p.startswith("/api/user")
        or p.startswith("/api/users")
        or p.startswith("/api/v1/users")
    ):
        return "کاربران و اشتراک"
    if p.startswith("/api/v1/"):
        return "Integration خارجی"
    if p.startswith("/api/admin/api-keys") or p.startswith("/api/admin/docs-access"):
        return "کلید و مستندات"
    if p.startswith("/api/admin/settings") or p.startswith("/api/admin/token"):
        return "تنظیمات و ورود"
    if p.startswith("/api/admin/workers") or p.startswith("/api/workers"):
        return "ورکرها"
    if "backup" in p or p.startswith("/api/system"):
        return "بک‌آپ و سیستم"
    if "analytics" in p:
        return "آمار"
    if "config" in p:
        return "ترتیب و کانفیگ"
    return "سایر"


def _risk_for(method: str, path: str) -> str:
    m = (method or "").upper()
    p = path or ""
    if m == "DELETE" or any(
        x in p
        for x in (
            "/reset",
            "/revoke",
            "/retry-errors",
            "/update",
            "/backup",
            "/reinstall",
            "/rotate",
        )
    ):
        return "danger"
    if m in ("POST", "PUT", "PATCH"):
        return "write"
    return "read"


# Persian title + one-line explain for routes missing/weak in openapi_fa.
_FALLBACK_FA: dict[str, tuple[str, str]] = {
    "GET /api/panel": ("لیست پنل‌های وصل‌شده", "همه پنل‌های ثبت‌شده را برای صفحه پنل‌ها برمی‌گرداند."),
    "POST /api/panel": ("افزودن پنل جدید", "یک پنل ریموت (مثل سنایی/مرزبان) را به Astra وصل می‌کند."),
    "GET /api/panel/{panel_id}": ("جزئیات یک پنل", "تنظیمات و وضعیت همان پنل را می‌خواند."),
    "PUT /api/panel/{panel_id}": ("ویرایش پنل", "آدرس، لاگین، نوع و تنظیمات پنل را عوض می‌کند."),
    "DELETE /api/panel/{panel_id}": ("حذف پنل", "پنل را از Astra قطع/حذف می‌کند؛ اکانت‌های وابسته آسیب می‌بینند."),
    "PUT /api/panel/{panel_id}/active": ("فعال/غیرفعال کردن پنل", "پنل را روشن یا خاموش می‌کند تا در ساخت کاربر و ساب شرکت کند یا نکند."),
    "PUT /api/panel/{panel_id}/move": ("جابه‌جایی پنل بین دسته‌ها", "پنل را به دستهٔ دیگر منتقل می‌کند."),
    "PUT /api/panel/reorder": ("مرتب‌سازی لیست پنل‌ها", "ترتیب نمایش پنل‌ها در UI را ذخیره می‌کند."),
    "POST /api/panel/{panel_id}/test": ("تست اتصال یک پنل", "لاگین و دسترسی به پنل ریموت را چک می‌کند."),
    "POST /api/panel/test-all": ("تست همه پنل‌ها", "اتصال همه پنل‌ها را یک‌جا بررسی می‌کند."),
    "GET /api/panel/{panel_id}/groups": ("گروه‌های روی پنل", "گروه‌ها/پلن‌های قابل انتخاب از پنل ریموت را می‌آورد."),
    "GET /api/panel/{panel_id}/inbounds": ("اینباندهای پنل", "لیست اینباند/کانفیگ‌های قابل انتخاب پنل را برمی‌گرداند."),
    "GET /api/panel/{panel_id}/marz-inbounds": ("اینباندهای مرزبان", "اینباندهای پنل مرزبان را برای انتخاب می‌خواند."),
    "GET /api/panel/{panel_id}/marz-protocols": ("پروتکل‌های مرزبان", "پروتکل‌های مجاز همان پنل مرزبان را لیست می‌کند."),
    "POST /api/panel/preview-groups": ("پیش‌نمایش گروه‌ها قبل از ذخیره", "با اطلاعات لاگین موقت، گروه‌های پنل را بدون ذخیره می‌بیند."),
    "POST /api/panel/preview-inbounds": ("پیش‌نمایش اینباندها", "اینباندهای پنل را قبل از افزودن پنل می‌خواند."),
    "POST /api/panel/preview-marz-inbounds": ("پیش‌نمایش اینباند مرزبان", "اینباند مرزبان را قبل از ذخیره پنل چک می‌کند."),
    "POST /api/panel/preview-marz-protocols": ("پیش‌نمایش پروتکل مرزبان", "پروتکل‌های مرزبان را قبل از ذخیره پنل می‌خواند."),
    "GET /api/panel-categories": ("لیست دستهٔ پنل‌ها", "دسته‌بندی‌های صفحه پنل‌ها را برمی‌گرداند."),
    "POST /api/panel-categories": ("ساخت دستهٔ پنل", "یک دسته جدید برای گروه‌بندی پنل‌ها می‌سازد."),
    "PUT /api/panel-categories/{category_id}": ("ویرایش دستهٔ پنل", "نام/ترتیب دسته پنل را عوض می‌کند."),
    "DELETE /api/panel-categories/{category_id}": ("حذف دستهٔ پنل", "دسته را پاک می‌کند؛ پنل‌ها معمولاً بدون دسته می‌مانند."),
    "PUT /api/admin/panel-categories/{category_id}": ("ویرایش دسته پنل (ادمین)", "همان ویرایش دسته پنل از مسیر ادمین."),
    "PUT /api/group-categories/{category_id}": ("ویرایش دستهٔ گروه فروش", "نام و ترتیب دستهٔ پلن‌های فروش را عوض می‌کند."),
    "GET /api/admin/docs-access": ("خواندن لیست دسترسی مستندات", "می‌گوید کدام APIها در /docs و برای کلید API فعال‌اند."),
    "PUT /api/admin/docs-access": ("ذخیره دسترسی مستندات", "لیست APIهای مجاز برای /docs و X-Api-Key را ذخیره می‌کند."),
    "POST /api/admin/docs-access/reset-defaults": ("بازنشانی به پیش‌فرض امن", "فقط APIهای امن فروشگاه را برای docs/کلید فعال می‌کند."),
    "PUT /api/admin/config-order/manual-lock": ("قفل ترتیب دستی کانفیگ", "ترتیب دستی ساب را قفل/باز می‌کند تا اتوماسیون جابه‌جا نکند."),
    "GET /api/admin/backup/prepare": ("آماده‌سازی فایل بک‌آپ", "بک‌آپ دیتابیس/تنظیمات را برای دانلود آماده می‌کند."),
    "GET /api/admin/backup/telegram": ("تنظیمات بک‌آپ تلگرام", "چت/توکن ارسال بک‌آپ به تلگرام را می‌خواند."),
    "PUT /api/admin/backup/telegram": ("ذخیره بک‌آپ تلگرام", "تنظیمات ارسال خودکار بک‌آپ به تلگرام را ذخیره می‌کند."),
    "POST /api/admin/backup/telegram/send": ("ارسال بک‌آپ به تلگرام", "همین الان یک بک‌آپ می‌سازد و به تلگرام می‌فرستد."),
    "POST /api/admin/backup/telegram/test": ("تست اتصال تلگرام بک‌آپ", "با تنظیمات فعلی یک پیام تست به تلگرام می‌فرستد."),
    "GET /api/admin/sub-cluster": ("وضعیت کلاستر ساب", "وضعیت edgeها و تنظیمات توزیع ساب را نشان می‌دهد."),
    "POST /api/admin/sub-cluster/settings": ("ذخیره تنظیمات کلاستر ساب", "پارامترهای کلاستر/توزیع ساب را عوض می‌کند."),
    "POST /api/admin/sub-cluster/edges": ("افزودن edge ساب", "یک سرور edge جدید به کلاستر ساب اضافه می‌کند."),
    "DELETE /api/admin/sub-cluster/edges/{edge_id}": ("حذف edge ساب", "یک edge را از کلاستر حذف می‌کند."),
    "POST /api/admin/sub-cluster/sync": ("همگام‌سازی کلاستر ساب", "تنظیمات/وضعیت را بین master و edgeها sync می‌کند."),
    "POST /api/admin/sub-cluster/test": ("تست کلاستر ساب", "سلامت edgeها و مسیر ساب را تست می‌کند."),
    "POST /api/admin/sub-cluster/cloudflare/token": ("ذخیره توکن Cloudflare کلاستر", "توکن API کلودفلر برای DNS/فیلور ساب را ثبت می‌کند."),
}


def _ops_meta(method: str, path: str) -> tuple[str, str, str]:
    """title, where, description from openapi_fa._OPS when available."""
    try:
        from app.openapi_fa import _OPS  # type: ignore

        hit = _OPS.get((method.lower(), path))
        if not hit:
            return "", "", ""
        if isinstance(hit, tuple) and len(hit) >= 1:
            title = str(hit[0] or "").strip()
            body = str(hit[1] or "").strip() if len(hit) >= 2 else ""
            where = ""
            for line in body.splitlines():
                clean = line.replace("*", "").strip()
                if clean.startswith("کجا"):
                    where = clean.split(":", 1)[-1].strip()
                    break
            return title, where, body
        if isinstance(hit, str):
            return hit.strip(), "", ""
    except Exception:  # noqa: BLE001
        pass
    return "", "", ""


def _extract_explain(body: str, summary: str) -> str:
    """One clear Persian sentence for the admin UI."""
    raw = (body or "").replace("**", "").strip()
    if raw:
        m = re.search(r"عملکرد دقیق:\s*(.+?)(?:\n\s*نتیجه|\n\s*$|$)", raw, re.S)
        if m:
            line = re.sub(r"\s+", " ", m.group(1)).strip()
            if line:
                return line[:280]
        # first non-meta paragraph
        for para in re.split(r"\n\s*\n", raw):
            p = re.sub(r"\s+", " ", para).strip()
            if not p or p.startswith("کجا") or p.startswith("|") or p.startswith("path:"):
                continue
            if p.startswith("ورودی") or p.startswith("بدنه") or p.startswith("query:"):
                continue
            return p[:280]
    s = (summary or "").strip()
    return s[:280] if s else ""


def _fallback_fa(key: str) -> tuple[str, str]:
    if key in _FALLBACK_FA:
        return _FALLBACK_FA[key]
    method, _, path = key.partition(" ")
    # Light heuristic so nothing is blank
    action = {
        "GET": "خواندن",
        "POST": "ایجاد/اجرا",
        "PUT": "به‌روزرسانی",
        "PATCH": "ویرایش جزئی",
        "DELETE": "حذف",
    }.get(method, method)
    title = f"{action} {path}"
    explain = f"این endpoint برای {action} مسیر {path} است."
    return title, explain


def catalog_from_app(app: Any) -> list[dict[str, Any]]:
    """Build selectable catalog from FastAPI routes (API paths only)."""
    from fastapi.routing import APIRoute

    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        path = route.path or ""
        if not path.startswith("/api"):
            continue
        if path.startswith("/api/internal"):
            continue
        route_summary = (route.summary or "").strip()
        route_desc = (route.description or "").strip()
        tags = list(route.tags or [])
        for method in sorted(route.methods or []):
            if method in ("HEAD", "OPTIONS"):
                continue
            key = route_key(method, path)
            if key in seen:
                continue
            seen.add(key)
            title, where, how = _ops_meta(method, path)
            fb_title, fb_explain = _fallback_fa(key)
            summary = title or (route_summary if route_summary and not route_summary.isascii() else "") or fb_title
            if summary == key or (summary.isascii() and summary == route_summary):
                summary = fb_title
            description = how or route_desc or fb_explain
            explain = _extract_explain(description, summary) or fb_explain
            if len(explain) < 12:
                explain = fb_explain
            if len(description) > 900:
                description = description[:900].rstrip() + "…"
            rows.append(
                {
                    "key": key,
                    "method": method,
                    "path": path if path.startswith("/") else "/" + path,
                    "summary": summary,
                    "explain": explain,
                    "description": description,
                    "where": where,
                    "category": _category_for(path),
                    "risk": _risk_for(method, path),
                    "tags": tags,
                    "default": key in DEFAULT_ROUTES,
                }
            )
    # Category order then path
    cat_rank = {
        "کاربران و اشتراک": 0,
        "گروه‌ها و پلن فروش": 1,
        "قالب ساخت کاربر": 2,
        "Integration خارجی": 3,
        "پنل‌ها و نودها": 4,
        "کلید و مستندات": 5,
        "تنظیمات و ورود": 6,
        "آمار": 7,
        "ترتیب و کانفیگ": 8,
        "ورکرها": 9,
        "بک‌آپ و سیستم": 10,
        "سایر": 99,
    }
    rows.sort(
        key=lambda r: (
            cat_rank.get(str(r["category"]), 50),
            r["path"],
            r["method"],
        )
    )
    return rows
