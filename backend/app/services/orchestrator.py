import asyncio
import logging
import re
import secrets
import time
from datetime import datetime, timezone

from sqlalchemy import and_, case, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.adapters.base import AdapterResult, UserPayload, coerce_unix_ts
from app.adapters.factory import get_adapter
from app.services.freeze_policy import may_freeze
from app.core.config import get_settings
from app.models.group import GroupPanel, UserGroup
from app.models.panel import Panel, PanelType
from app.models.user import PanelAccount, PanelAccountStatus, User, UserStatus
from app.services import quota as quota_math

logger = logging.getLogger("astra.usage")

# Marzban / PasarGuard username: 3–32 of [a-z0-9_]
_REMOTE_USER_RE = re.compile(r"^[a-z0-9_]{3,32}$")

# Per-user locks to avoid stampede on concurrent sub fetches
_user_locks: dict[int, asyncio.Lock] = {}
_locks_guard = asyncio.Lock()

# Shared cap for parallel remote create/delete/modify (lazy-init for event loop)
_panel_remote_sem: asyncio.Semaphore | None = None
# One admin/heal bulk retry at a time — avoids stampede on a recovering panel
_bulk_retry_lock = asyncio.Lock()


def bulk_retry_in_progress() -> bool:
    """True while admin/auto retry-all holds the global lock."""
    return _bulk_retry_lock.locked()
# One group panel-resync at a time per group (manual Apply + auto after save)
_group_resync_locks: dict[int, asyncio.Lock] = {}
_group_resync_running: set[int] = set()
# If admin changes panels mid-run: cancel current wave and re-apply latest membership
_group_resync_cancel: set[int] = set()
_group_resync_dirty_removed: dict[int, set[int]] = {}


def _group_resync_lock(group_id: int) -> asyncio.Lock:
    gid = int(group_id)
    lock = _group_resync_locks.get(gid)
    if lock is None:
        lock = asyncio.Lock()
        _group_resync_locks[gid] = lock
    return lock


def group_resync_in_progress(group_id: int) -> bool:
    return int(group_id) in _group_resync_running


def mark_group_resync_dirty(
    group_id: int, removed_panel_ids: list[int] | None = None
) -> None:
    """Queue a re-run with latest panel membership (e.g. panel removed mid-apply)."""
    gid = int(group_id)
    bucket = _group_resync_dirty_removed.setdefault(gid, set())
    for raw in removed_panel_ids or []:
        try:
            bucket.add(int(raw))
        except (TypeError, ValueError):
            continue
    _group_resync_cancel.add(gid)
    try:
        from app.services.ops_progress import update_job
        from app.services import ops_progress as _op

        jid = _op._group_jobs.get(gid)
        if jid:
            update_job(
                jid,
                message=(
                    "تغییر جدید گروه ثبت شد — این موج قطع می‌شود "
                    "و با آخرین پنل‌ها از نو روی ساب اعمال می‌شود…"
                ),
            )
    except Exception:  # noqa: BLE001
        pass


def group_resync_should_cancel(group_id: int) -> bool:
    return int(group_id) in _group_resync_cancel


def _remote_sem() -> asyncio.Semaphore:
    global _panel_remote_sem
    if _panel_remote_sem is None:
        n = int(getattr(get_settings(), "PANEL_REMOTE_CONCURRENCY", 20) or 20)
        _panel_remote_sem = asyncio.Semaphore(max(1, min(n, 64)))
    return _panel_remote_sem


def _is_not_found_err(err: str | None) -> bool:
    """True only for missing *user* — not inbound/tag validation noise."""
    low = (err or "").lower()
    # Marzban "Inbound X doesn't exist" must NEVER open create-on-modify.
    if "inbound" in low or ("tag" in low and "user" not in low and "کاربر" not in low):
        return False
    return any(
        x in low
        for x in (
            "user not found",
            "user does not exist",
            "user doesn't exist",
            "not found",
            "does not exist",
            "doesn't exist",
            "http 404",
            "یافت نشد",
            "پیدا نشد",
            "وجود ندارد",
            "کاربر یافت نشد",
            "کاربر پیدا نشد",
        )
    )


def _is_orm_session_err(err: str | None) -> bool:
    """Internal SQLAlchemy async misuse — never a real panel/user fault."""
    low = (err or "").lower()
    return any(
        x in low
        for x in (
            "greenlet_spawn",
            "await_only",
            "missinggreenlet",
            "detachedinstance",
            "not bound to a session",
            "missinggreenlet",
            "/e/20/xd2s",
            "خطای داخلی همگام",
        )
    )


def _is_blank_transport_err(err: str | None) -> bool:
    """Empty / detail-less transport failures (classic Sanaei ``request failed: ``)."""
    if _is_orm_session_err(err):
        return True
    raw = (err or "").strip()
    if not raw:
        return True
    low = raw.lower().rstrip(":").strip()
    if low in {
        "sanaei request failed",
        "request failed",
        "خطای نامشخص",
        "خطای پنل",
        "ایجاد در پنل ناموفق",
        "timeout/unreachable",
        "connecterror",
        "timeouterror",
        "readerror",
        "writeerror",
        "all connection attempts failed",
    }:
        return True
    if "all connection attempts failed" in low or "ssl connection timeout" in low:
        return True
    # ``sanaei request failed: `` / ``…failed: ConnectError`` with no useful body
    if "request failed" in low:
        after = raw.split(":", 1)[1].strip() if ":" in raw else ""
        if not after or after.lower() in {
            "connecterror",
            "timeouterror",
            "readerror",
            "writeerror",
            "cancellederror",
            "cancelederror",
        }:
            return True
    return False


def _is_timeout_err(err: str | None) -> bool:
    """Operation timed out — panel may still be up (slow / busy)."""
    if _is_blank_transport_err(err) or _is_orm_session_err(err):
        return True
    low = (err or "").lower()
    return any(
        x in low
        for x in (
            "timeout",
            "timed out",
            "time out",
            "زمان تمام",
            "پاسخ نداد",
            "waiting for panel response",
            "طول کشید",
            "تایم‌اوت",
            "تایم اوت",
            "تایم‌اوت شد",
            "sanaei request failed",
        )
    )


def _is_unreachable_err(err: str | None) -> bool:
    """Network / timeout / DNS — remote may be slow or briefly unreachable."""
    if _is_timeout_err(err) or _is_blank_transport_err(err):
        return True
    low = (err or "").lower()
    return any(
        x in low
        for x in (
            "connection",
            "connect",
            "unreachable",
            "refused",
            "reset by peer",
            "name or service not known",
            "nodename nor servname",
            "network is unreachable",
            "temporary failure",
            "ssl",
            "certificate",
            "handshake",
            "proxy error",
            "503",
            "502",
            "504",
            "قطع",
            "در دسترس",
            "worker unreachable",
            "broken pipe",
            "server disconnected",
        )
    )


def _is_auth_err(err: str | None) -> bool:
    """Wrong panel username/password — retries will never succeed until fixed."""
    low = (err or "").lower()
    return any(
        x in low
        for x in (
            "incorrect username or password",
            "wrong password",
            "invalid password",
            "invalid credentials",
            "authentication failed",
            "login failed",
            "unauthorized",
            "401",
            "رمز عبور",
            "رمز اشتباه",
            "نام کاربری یا رمز",
        )
    )


def _is_capacity_err(err: str | None) -> bool:
    """PasarGuard (etc.) group user-cap full — panel is online, slots are not.

    Retries cannot heal this until the remote group has free capacity or
    ``group_ids`` change. Must not inflate the Users «خطای واقعی» banner.
    """
    low = (err or "").lower()
    if "user limit reached" in low:
        return True
    if "limit reached" in low and ("user" in low or "group" in low or "3000" in low):
        return True
    if "ظرفیت" in (err or "") and ("پر" in (err or "") or "گروه" in (err or "")):
        return True
    return any(
        x in low
        for x in (
            "maximum users",
            "max users",
            "users limit",
            "quota of users",
            "too many users",
        )
    )


def _is_hard_down_err(err: str | None) -> bool:
    """Clear permanent/unreachable failure — safe to skip without retrying accounts."""
    if _is_auth_err(err):
        return True
    low = (err or "").lower()
    return any(
        x in low
        for x in (
            "name or service not known",
            "nodename nor servname",
            "getaddrinfo failed",
            "no address associated",
            "connection refused",
            "no route to host",
            "network is unreachable",
            "forbidden",
            "403",
        )
    )


def _short_panel_down_reason(err: str | None) -> str:
    """One-line Persian reason for banner / toast."""
    if _is_auth_err(err):
        return "نام کاربری یا رمز پنل اشتباه است"
    if _is_unreachable_err(err):
        return "پنل در دسترس نیست (قطع / تایم‌اوت)"
    detail = (err or "").strip()
    return detail[:80] if detail else "پنل پاسخ درست نمی‌دهد"


async def _verify_remote_user_exists(
    adapter,
    username: str,
    remote_id: str | None = None,
    *,
    timeout: float = 6.0,
) -> AdapterResult | None:
    """If the remote user already exists, return its usage result (clears false errors)."""
    uname = (username or "").strip()
    if not uname:
        return None
    try:
        try:
            coro = adapter.get_usage(uname, remote_id, expand_links=False)  # type: ignore[call-arg]
        except TypeError:
            try:
                coro = adapter.get_usage(uname, expand_links=False)  # type: ignore[call-arg]
            except TypeError:
                coro = adapter.get_usage(uname)
        res = await asyncio.wait_for(coro, timeout=timeout)
        if res and res.success:
            return res
    except Exception:  # noqa: BLE001
        return None
    return None


def _is_username_taken_err(err: str | None) -> bool:
    """Remote rejected create because username is reserved / owned elsewhere."""
    low = (err or "").lower()
    # Bare Persian «موجود» matches «موجود نیست» (does NOT exist) — never use alone.
    if any(
        x in low
        for x in (
            "already exist",
            "already exists",
            "already in use",
            "email already",
            "username already",
            "user already",
            "duplicate",
            "conflict",
            "in use",
            "تکراری",
            "قبلا ثبت",
            "قبلاً ثبت",
            "نام کاربری قبلا",
        )
    ):
        return True
    # Short HTTP 409 / Conflict without other wording
    if "409" in low and (
        "conflict" in low
        or "exist" in low
        or "user" in low
        or "username" in low
        or low.strip() in ("409", "http 409", "http 409 conflict")
        or "status code 409" in low
    ):
        return True
    return False


def _existing_remote_from_taken_err(err: str | None) -> str | None:
    """Parse ``email already in use: foo`` / ``username exists: bar`` → remote name."""
    raw = (err or "").strip()
    if not raw:
        return None
    m = re.search(
        r"(?:email|username|user|client)\s+already\s+in\s+use\s*:\s*([A-Za-z0-9_.\-]+)",
        raw,
        flags=re.I,
    )
    if m:
        return sanitize_remote_username(m.group(1))
    m = re.search(
        r"(?:already exists?|duplicate)\s*[:\-]?\s*([A-Za-z0-9_.\-]+)",
        raw,
        flags=re.I,
    )
    if m:
        name = sanitize_remote_username(m.group(1))
        return name if len(name) >= 3 else None
    return None


def sanitize_remote_username(name: str) -> str:
    """Force Marzban-family username rules (a-z 0-9 _, 3–32)."""
    s = re.sub(r"[^a-z0-9_]", "_", (name or "").strip().lower())
    s = re.sub(r"_+", "_", s).strip("_")
    if len(s) < 3:
        s = (s + "usr")[:3]
    return s[:32]


_OWNED_ALIAS_RE = re.compile(
    r"^(?P<base>.+?)_(?P<kind>[gp])(?P<num>\d+)(?P<extra>[0-9a-fA-F]*)?$",
    re.IGNORECASE,
)


def remote_belongs_to_astra_user(astra_username: str, remote: str | None) -> bool:
    """True only when ``remote`` is this Astra user's own panel identity.

    Accepts exact sanitize(username) and owned aliases ``{base}_gN`` / ``{base}_pN[hex]``
    (including 32-char truncation of the base). Rejects foreign shorts like ``sus``
    and near-name collisions like ``fastt_user766_70`` claiming ``fastt_user766_7_p3``.

    IMPORTANT: never use naive prefix checks (``rem_base == base[:len(rem_base)]`` or
    ``startswith(base)``) — ``user766_7`` is a prefix of ``user766_70``.
    """
    base = sanitize_remote_username(astra_username or "")
    rem = sanitize_remote_username(remote or "")
    if not base or not rem:
        return False
    if rem == base:
        return True
    m = _OWNED_ALIAS_RE.match(rem)
    if not m:
        return False
    kind = (m.group("kind") or "").lower()
    num = m.group("num") or ""
    extra = (m.group("extra") or "").lower()
    if kind not in ("g", "p") or not num:
        return False
    suffix = f"_{kind}{num}{extra}"
    # Full base fits with suffix.
    full = sanitize_remote_username(f"{base}{suffix}")
    if rem == full:
        return True
    # Only when base+suffix would exceed 32 chars may the base be truncated —
    # and then rem must equal exactly that truncated form (not any shorter prefix).
    keep = max(3, 32 - len(suffix))
    if len(base) > keep:
        truncated = sanitize_remote_username(f"{base[:keep]}{suffix}")
        return rem == truncated
    return False


def owned_remote_or_none(astra_username: str, remote: str | None) -> str | None:
    """Return the exact remote when it belongs to this Astra user.

    Keep panel casing — Marzban/PasarGuard usernames are case-sensitive.
    """
    rem = (remote or "").strip()
    if not rem:
        return None
    if remote_belongs_to_astra_user(astra_username, rem):
        return rem
    return None


def resolve_remote_lookup_username(
    astra_username: str | None,
    remote_username: str | None,
) -> str:
    """Primary panel username for GET/PUT (preserve stored casing)."""
    stored = (remote_username or "").strip()
    if stored:
        return stored
    return sanitize_remote_username(astra_username or "")


def remote_lookup_username_fallbacks(
    astra_username: str | None,
    remote_username: str | None,
) -> list[str]:
    """Try exact stored name, then lowercase twin once — never spray case variants."""
    primary = resolve_remote_lookup_username(astra_username, remote_username)
    out: list[str] = []
    seen: set[str] = set()
    for name in (
        primary,
        sanitize_remote_username(remote_username or astra_username or ""),
    ):
        s = (name or "").strip()
        if not s or s in seen:
            continue
        seen.add(s)
        out.append(s)
    return out or [sanitize_remote_username(astra_username or "") or "usr"]


def preferred_remote_username(
    user: "User",
    account: "PanelAccount",
    *,
    shared_panel: bool,
    group_id: int | None,
) -> str:
    """Pick create/modify remote name; never keep a foreign sticky remote."""
    existing = (getattr(account, "remote_username", None) or "").strip()
    owned = owned_remote_or_none(getattr(user, "username", "") or "", existing)
    if owned:
        return owned
    if existing and not owned:
        # Drop contaminated mapping (shared ``sus``, etc.) before recreate.
        account.remote_username = None
        if hasattr(account, "remote_id"):
            account.remote_id = None
    gid = int(group_id) if group_id else 0
    if shared_panel and gid > 0:
        return make_group_remote_username(user.username, gid)
    # New remotes are always lowercase Marzban-safe — never probe mixed-case twins.
    return sanitize_remote_username(user.username or "")


def make_remote_username_alias(
    astra_username: str,
    *,
    panel_id: int,
    attempt: int = 0,
) -> str:
    """Unique remote name clearly tied to Astra user + panel.

    attempt 0 → `{base}_p{panel_id}`  e.g. testttt_p2
    attempt 1+ → `{base}_p{panel_id}{hex}` so retries never collide
    """
    base = sanitize_remote_username(astra_username)
    if attempt <= 0:
        suffix = f"_p{int(panel_id)}"
    else:
        suffix = f"_p{int(panel_id)}{secrets.token_hex(1)}"
    keep = max(3, 32 - len(suffix))
    candidate = f"{base[:keep]}{suffix}"
    return sanitize_remote_username(candidate)[:32]


def make_group_remote_username(astra_username: str, group_id: int) -> str:
    """Remote name when several Astra groups share one panel: ``{base}_g{group_id}``."""
    base = sanitize_remote_username(astra_username)
    suffix = f"_g{int(group_id)}"
    keep = max(3, 32 - len(suffix))
    return sanitize_remote_username(f"{base[:keep]}{suffix}")[:32]


def _astra_note(user: User, remote_username: str) -> str:
    """Tag remote note so panel admins see Astra ownership."""
    base = (user.note or "").strip()
    tag = f"Astra:{user.username}"
    if remote_username and remote_username != user.username:
        tag = f"{tag}→{remote_username}"
    if tag in base:
        return base
    return f"{tag} | {base}".strip(" |") if base else tag


def _format_remote_error(
    panel: Panel | None,
    *,
    action: str,
    err: str | None,
    username: str | None = None,
) -> str:
    """Human-readable panel error for admin UI (Persian first, then tech detail)."""
    pname = "پنل"
    ptype = ""
    base = ""
    if panel is not None:
        try:
            pname = (getattr(panel, "name", None) or "پنل")
            raw = getattr(panel, "type", None)
            ptype = raw.value if hasattr(raw, "value") else (str(raw) if raw else "")
            base = str(getattr(panel, "base_url", "") or "").rstrip("/")
        except Exception:  # noqa: BLE001 — DetachedInstanceError / MissingGreenlet
            pname = "پنل"
    detail = (err or "").strip() or "خطای نامشخص"
    # Never surface raw SQLAlchemy session errors as the "panel response"
    orm_hit = _is_orm_session_err(detail)
    if orm_hit:
        detail = (
            "خطای داخلی همگام‌سازی (Session) — دوباره تلاش کنید؛ "
            "این خطای پنل نیست و با تلاش مجدد باید برطرف شود"
        )

    # Lead with what the admin must understand — not raw English / empty failures.
    if orm_hit:
        summary = "خطای داخلی Astra موقع همگام‌سازی (نه قطعی پنل)"
        how = "«تلاش مجدد» بزنید؛ درخواست دوباره به پنل ارسال می‌شود."
    elif _is_auth_err(detail):
        summary = "یوزر/رمز ورود این پنل در Astra اشتباه است"
        how = "در تنظیمات پنل یوزر و پسورد (یا توکن) را درست کنید؛ تا آن وقت تلاش مجدد بی‌فایده است."
    elif _is_capacity_err(detail):
        summary = "ظرفیت گروه روی پنل پر است (سقف کاربر)"
        how = "جا خالی کنید یا group_ids را عوض کنید؛ این قطع اتصال نیست."
    elif _is_username_taken_err(detail):
        summary = "این نام روی پنل قبلاً گرفته شده"
        how = "Astra معمولاً با پسوند یکتا مثل name_p35 دوباره می‌سازد؛ اگر ماند، روی پنل همان نام را چک کنید."
    elif _is_not_found_err(detail):
        summary = "کاربر روی این پنل پیدا نشد"
        how = "هنوز ساخته نشده یا از پنل پاک شده — «تلاش مجدد» دوباره می‌سازد."
    elif _is_blank_transport_err(detail) or _is_timeout_err(detail):
        summary = (
            "پنل موقع ساخت/آپدیت جواب نداد (کند، شلوغ، یا قطع لحظه‌ای) "
            "— مشکل از نام کاربر یا پسوند _p… نیست"
        )
        how = (
            "اگر «تست اتصال» پنل سبز است، «تلاش مجدد» بزنید. "
            "اگر تست هم قرمز است، پنل/تونل را بررسی کنید."
        )
    elif _is_unreachable_err(detail):
        summary = "ارتباط شبکه با پنل برقرار نشد"
        how = (
            "ممکن است فقط از سرور Astra نرسد؛ تست اتصال را بزنید و بعد تلاش مجدد."
        )
    else:
        summary = "عملیات روی این پنل ناموفق بود"
        how = "متن «جزئیات فنی» را ببینید؛ معمولاً با تلاش مجدد یا اصلاح تنظیمات پنل رفع می‌شود."

    parts = [
        f"خلاصه: {summary}",
        f"چکار کنید: {how}",
        f"عملیات: {action}",
        f"پنل: {pname}",
    ]
    if ptype:
        parts.append(f"نوع: {ptype}")
    if username:
        uname_line = f"نام روی پنل: {username}"
        if "_p" in str(username):
            uname_line += " (پسوند _p… فقط برای یکتا بودن است؛ خودش خطا نیست)"
        parts.append(uname_line)
    if base:
        parts.append(f"آدرس: {base}")
    tech = detail if detail and detail != "خطای نامشخص" else "(پنل جزئیات بیشتری برنگرداند)"
    parts.append(f"جزئیات فنی: {tech}")
    return "\n".join(parts)


def coefficient_from_config(config: dict | None) -> float:
    return quota_math.norm_coeff((config or {}).get("coefficient", 1))


def _norm_coeff(raw: float | None, default: float = 1.0) -> float:
    return quota_math.norm_coeff(raw, default)


def account_weighted_usage(account: PanelAccount, coeff: float) -> int:
    """Astra-facing usage for one panel (period-locked when anchors are set)."""
    applied = getattr(account, "applied_coefficient", None)
    c = _norm_coeff(applied if applied is not None else coeff)
    return quota_math.weighted_bytes(
        int(account.used_traffic or 0),
        c,
        anchor_raw=int(getattr(account, "coeff_anchor_raw", 0) or 0),
        anchor_weighted=int(getattr(account, "coeff_anchor_weighted", 0) or 0),
    )


# After a live remote pull, if stored used is this far above Σ weighted meters,
# treat it as sticky inflate (not a real banked peak) and shrink.
_INFLATE_AUTO_SHRINK_GAP = 50 * 1024 * 1024


def _assign_user_used_traffic(
    user: User, total: int, *, allow_shrink: bool = False
) -> int:
    """Write ``user.used_traffic``.

    By default usage is monotonic: removing a panel/config must never refund
    volume the user already burned. Pass ``allow_shrink=True`` only for
    intentional admin resets / inflate reconcile.
    """
    new = max(0, int(total or 0))
    if allow_shrink:
        user.used_traffic = new
        return new
    cur = int(user.used_traffic or 0)
    if new < cur:
        return cur
    user.used_traffic = new
    return new


def _assign_usage_after_meter_update(
    user: User, total: int, *, live_pull: bool = False
) -> int:
    """A live pull can be partial. Only a deliberate reset may refund usage."""
    return _assign_user_used_traffic(user, total)


def apply_coefficient_period(account: PanelAccount, new_coeff: float) -> bool:
    """Period-lock prior raw at the old coefficient, then switch to ``new_coeff``.

    When the live group coefficient changes, freeze
    ``weighted_so_far = anchor_w + (raw - anchor_r) * old_c`` into the new
    anchors so historical bytes are never re-multiplied by the new rate.
    """
    new_c = _norm_coeff(new_coeff)
    applied = getattr(account, "applied_coefficient", None)
    raw = int(account.used_traffic or 0)
    if applied is None:
        account.applied_coefficient = new_c
        if getattr(account, "coeff_anchor_raw", None) is None:
            account.coeff_anchor_raw = 0
        if getattr(account, "coeff_anchor_weighted", None) is None:
            account.coeff_anchor_weighted = 0
        return True
    old_c = _norm_coeff(applied)
    if abs(old_c - new_c) < 1e-9:
        return False
    ar = int(getattr(account, "coeff_anchor_raw", 0) or 0)
    aw = int(getattr(account, "coeff_anchor_weighted", 0) or 0)
    weighted_so_far = aw + int(round(max(0, raw - ar) * old_c))
    account.coeff_anchor_raw = raw
    account.coeff_anchor_weighted = weighted_so_far
    account.applied_coefficient = new_c
    return True


def remote_data_limit_bytes(
    user_limit: int,
    config: dict | None,
    *,
    used_weighted_total: int = 0,
    used_raw_on_panel: int = 0,
    active_panel_count: int = 1,
) -> int:
    """Remote ceiling = used_raw + (remaining / coeff / live_panel_count)."""
    return quota_math.remote_data_limit(
        user_limit,
        used_weighted_total=used_weighted_total,
        used_raw_on_panel=used_raw_on_panel,
        coefficient=coefficient_from_config(config),
        active_panel_count=active_panel_count,
    )


def _remote_status_for_user(user: User) -> str:
    """Status string pushed to remotes. limited/expired cut traffic even if remote has leftover."""
    st = user.status
    if may_freeze(user):
        return st.value
    if st == UserStatus.on_hold:
        return UserStatus.on_hold.value
    return UserStatus.active.value


def build_user_payload(
    user: User,
    *,
    uuid: str | None,
    panel_config: dict | None,
    used_weighted_total: int | None = None,
    used_raw_on_panel: int = 0,
    remote_username: str | None = None,
    active_panel_count: int = 1,
) -> UserPayload:
    """Build remote payload.

    Active: each panel gets used_raw + remaining/coeff/N_panels (self-cuts near sale end).
    Limited/expired/disabled: freeze at current raw + disabled status on ALL panels.
    Coefficient also drives Astra usage Σ(raw×coeff).

    remote_username: optional per-panel alias when Astra name is taken on that panel.
    """
    cfg = {
        **(panel_config or {}),
        "proxy_settings": user.proxy_settings or {},
        "data_limit_reset_strategy": user.data_limit_reset_strategy,
    }
    explicit_proxies = (user.proxy_settings or {}).get("proxies")
    if isinstance(explicit_proxies, dict) and explicit_proxies:
        cfg["proxies"] = explicit_proxies
    used_w = (
        int(used_weighted_total)
        if used_weighted_total is not None
        else int(user.used_traffic or 0)
    )
    status = _remote_status_for_user(user)
    hold_dur = 0
    try:
        hold_dur = max(0, int(getattr(user, "on_hold_expire_duration", 0) or 0))
    except (TypeError, ValueError):
        hold_dur = 0
    if hold_dur > 0:
        cfg["on_hold_expire_duration"] = hold_dur
        # Guard API uses days; adapters that need seconds keep on_hold_expire_duration
        cfg["on_hold_timeout_days"] = max(1, min(365, (hold_dur + 86399) // 86400))
    data_limit = remote_data_limit_bytes(
        user.data_limit or 0,
        cfg,
        used_weighted_total=used_w,
        used_raw_on_panel=used_raw_on_panel,
        active_panel_count=active_panel_count,
    )
    # Sale finished → freeze every remote so leftover raw bytes cannot be used
    if status in ("limited", "expired", "disabled"):
        used_r = max(0, int(used_raw_on_panel or 0))
        if int(user.data_limit or 0) > 0:
            data_limit = max(1, used_r) if used_r > 0 else 1
    uname = sanitize_remote_username(remote_username or user.username)
    expire = user.expire or None
    # Marzban / PasarGuard / Rebecca reject expire together with on_hold
    if status == "on_hold":
        expire = None
    return UserPayload(
        username=uname,
        data_limit=data_limit,
        expire=expire,
        status=status,
        note=_astra_note(user, uname),
        uuid=uuid,
        config=cfg,
    )


async def create_user_with_collision_alias(
    adapter,
    payload: UserPayload,
    *,
    astra_username: str,
    panel_id: int,
    timeout: float = 30.0,
    max_alias_attempts: int = 2,
    probe_timeout: float = 4.0,
) -> AdapterResult:
    """Create on remote; if username taken/unreadable, retry with `{name}_p{panel}` aliases.

    ``max_alias_attempts``: how many alias tries after the preferred name
    (0 = preferred only). Keep small on the create-user HTTP path so a dead
    panel cannot stall for minutes.
    """
    preferred = sanitize_remote_username(payload.username or astra_username)
    payload.username = preferred
    payload.note = payload.note  # already tagged in build_user_payload

    last = _fail_result("create failed")
    alias_limit = max(0, int(max_alias_attempts))
    # attempt -1 = preferred name; 0..alias_limit-1 = aliases
    for attempt in range(-1, alias_limit):
        if attempt >= 0:
            alias = make_remote_username_alias(
                astra_username, panel_id=panel_id, attempt=attempt
            )
            if alias == payload.username:
                alias = make_remote_username_alias(
                    astra_username, panel_id=panel_id, attempt=attempt + 1
                )
            payload.username = alias
            # Refresh note tag for new alias
            # (payload.note may already contain Astra: — keep short)
            if payload.note and "Astra:" in str(payload.note):
                payload.note = re.sub(
                    r"Astra:\S+",
                    f"Astra:{astra_username}→{alias}",
                    str(payload.note),
                    count=1,
                )
            else:
                payload.note = f"Astra:{astra_username}→{alias}"
            logger.info(
                "create alias retry panel=%s astra=%s remote=%s attempt=%s",
                panel_id,
                astra_username,
                alias,
                attempt,
            )
        try:
            last = await asyncio.wait_for(adapter.create_user(payload), timeout=timeout)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            last = _fail_result(_exc_msg(e))
            # Timeout: confirm preferred/alias might already exist (short probe)
            try:
                usage = await asyncio.wait_for(
                    adapter.get_usage(payload.username, expand_links=False),  # type: ignore[call-arg]
                    timeout=probe_timeout,
                )
                if usage and usage.success:
                    return usage
            except TypeError:
                try:
                    usage = await asyncio.wait_for(
                        adapter.get_usage(payload.username), timeout=probe_timeout
                    )
                    if usage and usage.success:
                        return usage
                except Exception:
                    pass
            except Exception:
                pass
            continue

        if last.success:
            # Ensure remote_username is the name we actually used — and ours.
            claimed = owned_remote_or_none(
                astra_username, last.remote_username or payload.username
            )
            if not claimed:
                logger.warning(
                    "create success with foreign remote panel=%s astra=%s remote=%s — alias",
                    panel_id,
                    astra_username,
                    last.remote_username,
                )
                # Do not persist foreign binding; try alias instead.
                if attempt < 0 and alias_limit > 0:
                    continue
                last = _fail_result(
                    f"foreign remote refused: {last.remote_username or '?'}"
                )
                break
            last.remote_username = claimed
            return last

        # Username taken / exists → MODIFY in place (apply new data_limit).
        # Never invent `{base}_p{panel}` twins when the real remote is already there.
        # CRITICAL: only adopt names that belong to THIS Astra user — never bind
        # foreign shorts like ``sus`` from ``already in use: sus`` onto unrelated
        # users (that contaminated quota for dozens of accounts).
        if _is_username_taken_err(last.error) or (
            attempt < 0 and _is_not_found_err(last.error)
        ):
            # Sanaei often says ``email already in use: mamadammmm_p35`` while we
            # tried ``_g*`` — adopt that live name only when it is ours.
            existing = _existing_remote_from_taken_err(last.error)
            owned = owned_remote_or_none(astra_username, existing)
            if owned and owned != payload.username:
                payload.username = owned
            elif existing and not owned:
                logger.warning(
                    "refuse foreign remote adopt panel=%s astra=%s claimed=%s",
                    panel_id,
                    astra_username,
                    existing,
                )
                # Fall through to alias mint — do not modify/get_usage foreign name.
                if _is_username_taken_err(last.error) or (
                    attempt < 0 and _is_not_found_err(last.error)
                ):
                    continue
            try:
                mod = await asyncio.wait_for(
                    adapter.modify_user(payload), timeout=timeout
                )
                if mod and mod.success:
                    claimed = owned_remote_or_none(
                        astra_username, mod.remote_username or payload.username
                    )
                    if not claimed:
                        # Adapter returned a foreign identity — treat as failure.
                        logger.warning(
                            "modify returned foreign remote panel=%s astra=%s remote=%s",
                            panel_id,
                            astra_username,
                            mod.remote_username,
                        )
                    else:
                        mod.remote_username = claimed
                        return mod
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                pass
            # Remote already there but modify flaky — adopt via get_usage.
            try:
                usage = await asyncio.wait_for(
                    adapter.get_usage(  # type: ignore[call-arg]
                        payload.username, expand_links=True
                    ),
                    timeout=probe_timeout,
                )
                if usage and usage.success:
                    claimed = owned_remote_or_none(
                        astra_username, usage.remote_username or payload.username
                    )
                    if claimed:
                        usage.remote_username = claimed
                        return usage
            except TypeError:
                try:
                    usage = await asyncio.wait_for(
                        adapter.get_usage(payload.username), timeout=probe_timeout
                    )
                    if usage and usage.success:
                        claimed = owned_remote_or_none(
                            astra_username, usage.remote_username or payload.username
                        )
                        if claimed:
                            usage.remote_username = claimed
                            return usage
                except Exception:  # noqa: BLE001
                    pass
            except Exception:  # noqa: BLE001
                pass
            # Only alias when modify also failed — last resort for brand-new creates.
            if _is_username_taken_err(last.error) or (
                attempt < 0 and _is_not_found_err(last.error)
            ):
                continue
        # Opaque failure on preferred: one alias try only for true first-time create
        if attempt < 0 and alias_limit > 0:
            continue
        break

    return last


async def _lock_for_user(user_id: int) -> asyncio.Lock:
    async with _locks_guard:
        lock = _user_locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            _user_locks[user_id] = lock
        return lock


def merge_group_panel_configs(a: dict, b: dict) -> dict:
    """Merge two GroupPanel configs (legacy helper for scripts / probes).

    Prefer per-group PanelAccounts — coefficients must stay independent.
    """
    out = {**a, **b}

    # protocols: union preserving order
    pa = a.get("protocols") if isinstance(a.get("protocols"), list) else []
    pb = b.get("protocols") if isinstance(b.get("protocols"), list) else []
    if pa or pb:
        seen_p: list[str] = []
        for p in list(pa) + list(pb):
            s = str(p).lower().strip()
            if s and s not in seen_p:
                seen_p.append(s)
        out["protocols"] = seen_p

    # inbounds: per-protocol tag union
    ia = a.get("inbounds") if isinstance(a.get("inbounds"), dict) else {}
    ib = b.get("inbounds") if isinstance(b.get("inbounds"), dict) else {}
    if ia or ib:
        merged_ib: dict[str, list[str]] = {}
        for proto in list(ia.keys()) + list(ib.keys()):
            key = str(proto).lower().strip()
            if not key:
                continue
            tags: list[str] = []
            for src in (ia.get(proto), ia.get(key), ib.get(proto), ib.get(key)):
                if isinstance(src, list):
                    tags.extend(str(t).strip() for t in src if t and str(t).strip())
                elif isinstance(src, str) and src.strip():
                    tags.append(src.strip())
            uniq: list[str] = []
            for t in tags:
                if t not in uniq:
                    uniq.append(t)
            if uniq:
                merged_ib[key] = uniq
        out["inbounds"] = merged_ib

    # PasarGuard group ids: union
    for key in ("remote_group_ids", "group_ids"):
        va = a.get(key) if isinstance(a.get(key), list) else []
        vb = b.get(key) if isinstance(b.get(key), list) else []
        if va or vb:
            ids: list[int] = []
            for x in list(va) + list(vb):
                try:
                    i = int(x)
                except (TypeError, ValueError):
                    continue
                if i not in ids:
                    ids.append(i)
            out[key] = ids

    out["coefficient"] = max(coefficient_from_config(a), coefficient_from_config(b))
    return out


async def resolve_panels_for_groups(
    db: AsyncSession, group_ids: list[int]
) -> list[tuple[Panel, dict, int]]:
    """Return one (panel, config, group_id) per GroupPanel link.

    Same panel in multiple groups → multiple targets (separate remote accounts)
    so each group's coefficient applies only to that group's traffic.
    Skips inactive panels and disabled sales groups.
    """
    if not group_ids:
        return []
    from app.models.group import Group

    result = await db.execute(
        select(GroupPanel)
        .join(Group, Group.id == GroupPanel.group_id)
        .where(
            GroupPanel.group_id.in_(group_ids),
            Group.is_disabled.is_(False),
        )
        .options(selectinload(GroupPanel.panel))
        .order_by(GroupPanel.group_id.asc(), GroupPanel.priority.desc())
    )
    links = result.scalars().all()
    out: list[tuple[Panel, dict, int]] = []
    seen_keys: set[tuple[int, int]] = set()
    for link in links:
        panel = link.panel
        if not panel or not panel.is_active:
            continue
        gid = int(link.group_id)
        key = (int(panel.id), gid)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        out.append((panel, dict(link.config or {}), gid))
    return out


def _normalize_panel_targets(
    panels: list[tuple[Panel, dict] | tuple[Panel, dict, int]],
) -> list[tuple[Panel, dict, int]]:
    """Accept legacy (panel, cfg) or new (panel, cfg, group_id) tuples."""
    out: list[tuple[Panel, dict, int]] = []
    for item in panels:
        if len(item) >= 3:
            panel, cfg, gid = item[0], item[1], int(item[2])
        else:
            panel, cfg = item[0], item[1]
            gid = 0
        out.append((panel, dict(cfg or {}), gid))
    return out


def _exc_msg(exc: BaseException) -> str:
    """TimeoutError and some OS errors have empty str() — always return something useful."""
    msg = str(exc).strip()
    if msg:
        return msg
    if isinstance(exc, asyncio.TimeoutError):
        return "Timeout waiting for panel response"
    return exc.__class__.__name__


def _fail_result(error: str) -> AdapterResult:
    return AdapterResult(
        success=False,
        error=error or "Unknown panel error",
        links=[],
        used_traffic=0,
        remote_username=None,
        remote_id=None,
        uuid=None,
    )


# Soft marker: overall budget cancelled an in-flight create — not a real panel fault.
_PROVISION_BUDGET_SOFT = "__PROVISION_BUDGET__"


async def provision_user_on_panels(
    db: AsyncSession,
    user: User,
    panels: list[tuple[Panel, dict] | tuple[Panel, dict, int]],
    *,
    fast: bool = False,
    overall_timeout: float | None = None,
    skip_astra_rebuild: bool = False,
    gaps_only: bool = False,
) -> list[PanelAccount]:
    """Create one remote account per (panel × group) in parallel.

    When several Astra groups share a panel, each group gets its own remote
    user (``username_g{id}``) so raw usage × that group's coefficient is exact.

    Remote failures never raise — those accounts stay ``error`` so Astra user
    still exists and a later heal/retry can finish them.

    ``fast=True`` (create-user HTTP path): all targets start together (high
    concurrency). Per-panel timeout is generous enough for PasarGuard; overall
    budget scales with waves. When the budget expires we never cancel sibling
    creates — unfinished slots stay ``pending`` and finish via leftover apply
    + durable drain (so one slow/broken panel cannot leave ۱۱/۲۶ forever).

    ``skip_astra_rebuild=True``: leave Xray/nginx rebuild to the caller (e.g. one
    rebuild per panel after a whole group resync wave).
    """
    targets = _normalize_panel_targets(panels)
    if not targets:
        return []

    t_prov = time.monotonic()
    n_targets = len(targets)
    # Parallel create: enough slots so most/all panels start at once.
    # Global shared sem is too small when many groups × panels queue up.
    if fast:
        # PasarGuard/Marz under load often need >20s; sticky timeout was noise.
        create_timeout = 28.0
        alias_attempts = 1
        probe_timeout = 5.0
        sem_limit = max(28, min(56, n_targets))
        waves = max(1, (n_targets + sem_limit - 1) // sem_limit)
        # One wave ≈ one create_timeout; never let a caller 45s cancel wave 2+.
        auto_budget = min(240.0, waves * create_timeout + 20.0)
        if overall_timeout is not None:
            budget = max(float(overall_timeout), auto_budget * 0.9)
        else:
            budget = auto_budget
        # PasarGuard create is link-light; hydrate must have room or sub stays empty.
        hydrate_budget = min(45.0, max(14.0, 0.35 * n_targets + 10.0))
        sem: asyncio.Semaphore = asyncio.Semaphore(sem_limit)
    else:
        create_timeout = 32.0
        alias_attempts = 2
        probe_timeout = 6.0
        sem_limit = max(20, min(48, n_targets))
        waves = max(1, (n_targets + sem_limit - 1) // sem_limit)
        auto_budget = min(280.0, waves * create_timeout + 25.0)
        if overall_timeout is not None:
            budget = max(float(overall_timeout), auto_budget * 0.9)
        else:
            budget = auto_budget
        hydrate_budget = min(50.0, max(16.0, 0.4 * n_targets + 12.0))
        sem = asyncio.Semaphore(sem_limit)

    panel_ids = list({p.id for p, _, _ in targets})
    existing_rows = await db.execute(
        select(PanelAccount).where(
            PanelAccount.user_id == user.id,
            PanelAccount.panel_id.in_(panel_ids),
        )
    )
    existing = list(existing_rows.scalars().all())
    by_key: dict[tuple[int, int], PanelAccount] = {}
    legacy_by_panel: dict[int, PanelAccount] = {}
    for a in existing:
        gid = getattr(a, "group_id", None)
        if gid is None:
            # Prefer a non-deleted legacy row per panel
            prev_leg = legacy_by_panel.get(int(a.panel_id))
            if prev_leg is None or (
                prev_leg.status == PanelAccountStatus.deleted
                and a.status != PanelAccountStatus.deleted
            ):
                legacy_by_panel[int(a.panel_id)] = a
        else:
            key = (int(a.panel_id), int(gid))
            prev = by_key.get(key)
            if prev is None or (
                prev.status == PanelAccountStatus.deleted
                and a.status != PanelAccountStatus.deleted
            ):
                by_key[key] = a

    panel_counts: dict[int, int] = {}
    for p, _, gid in targets:
        if gid:
            panel_counts[p.id] = panel_counts.get(p.id, 0) + 1

    # Assign legacy merged accounts to the lowest group_id on that panel
    claimed_legacy: set[int] = set()
    for panel, _cfg, group_id in sorted(targets, key=lambda t: (t[0].id, t[2])):
        if not group_id:
            continue
        key = (panel.id, group_id)
        if key in by_key:
            continue
        leg = legacy_by_panel.get(panel.id)
        if leg is not None and leg.id not in claimed_legacy:
            leg.group_id = group_id
            by_key[key] = leg
            claimed_legacy.add(leg.id)

    jobs: list[tuple[PanelAccount, Panel, UserPayload, int]] = []
    created_any = False
    for panel, config, group_id in targets:
        gid = int(group_id or 0)
        key = (panel.id, gid) if gid else (panel.id, 0)
        account = by_key.get(key) if gid else None
        if account is None and not gid:
            account = legacy_by_panel.get(panel.id)
        if gaps_only and not _account_needs_remote_provision(account):
            continue
        if account is None:
            account = PanelAccount(
                user_id=user.id,
                panel_id=panel.id,
                group_id=gid or None,
                status=PanelAccountStatus.pending,
            )
            db.add(account)
            if gid:
                by_key[key] = account
            created_any = True
        else:
            account.group_id = gid or account.group_id

        shared = panel_counts.get(panel.id, 0) > 1 and gid > 0
        preferred = preferred_remote_username(
            user, account, shared_panel=shared, group_id=gid or None
        )

        payload = build_user_payload(
            user,
            uuid=account.uuid,
            panel_config=config,
            remote_username=preferred,
            active_panel_count=max(1, len({int(p.id) for p, _c, _g in targets})),
        )
        jobs.append((account, panel, payload, gid))

    if not jobs:
        return []
    if created_any:
        await db.flush()
    # Release SQLite write lock before remote HTTP (can take tens of seconds).
    # expire_on_commit=False keeps account objects usable after commit.
    try:
        await db.commit()
    except Exception:  # noqa: BLE001
        pass

    # Astra local: skip per-user xray/nginx rebuild during the parallel wave —
    # 1000+ clients × N concurrent rebuilds caused «Timeout waiting for panel
    # response» on Out* panels. One rebuild per panel after the wave.
    astra_panel_ids: set[int] = set()
    for i, (account, panel, payload, gid) in enumerate(jobs):
        if panel.type != PanelType.astra:
            continue
        astra_panel_ids.add(int(panel.id))
        cfg = dict(payload.config or {})
        cfg["_astra_skip_nginx"] = True
        cfg["_astra_skip_rebuild"] = True
        payload.config = cfg
        jobs[i] = (account, panel, payload, gid)

    async def _remote(
        panel: Panel,
        payload: UserPayload,
        account: PanelAccount,
        gid: int,
        *,
        prefer_modify: bool,
    ) -> AdapterResult:
        adapter = get_adapter(panel)
        t0 = time.monotonic()
        # Local Astra upsert is DB-only when rebuild is deferred.
        # Sanaei on hot boxes often needs well above the default create_timeout.
        if panel.type == PanelType.astra:
            panel_timeout = max(float(create_timeout), 35.0)
        elif panel.type == PanelType.sanaei:
            # Worker hop (~16s) + local create on hot 3x-ui (~26–35s).
            panel_timeout = max(float(create_timeout), 55.0)
        else:
            panel_timeout = float(create_timeout)
        try:
            async with sem:
                if prefer_modify:
                    try:
                        mod = await _modify_user_all_names(
                            adapter,
                            payload,
                            astra_username=str(user.username or ""),
                            panel_id=int(panel.id),
                            group_id=int(gid) or None,
                            remote_username=(account.remote_username or "").strip()
                            or (payload.username or "").strip()
                            or None,
                            remote_id=(account.remote_id or "").strip() or None,
                            uuid=(account.uuid or payload.uuid or "").strip() or None,
                            timeout=panel_timeout,
                        )
                        if mod.success:
                            return mod
                        # Only create when every known name is truly missing
                        if not _is_not_found_err(mod.error):
                            return mod
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001
                        pass
                return await create_user_with_collision_alias(
                    adapter,
                    payload,
                    astra_username=user.username,
                    panel_id=panel.id,
                    timeout=panel_timeout,
                    max_alias_attempts=alias_attempts,
                    probe_timeout=probe_timeout,
                )
        except asyncio.CancelledError:
            # Soft: overall gather cancelled us — heal will finish; not a panel fault
            return _fail_result(_PROVISION_BUDGET_SOFT)
        except Exception as exc:  # noqa: BLE001
            return _fail_result(_exc_msg(exc) or "خطای پنل")
        finally:
            logger.info(
                "provision panel=%s type=%s astra=%s remote=%s dt=%.2fs",
                panel.name,
                getattr(panel.type, "value", panel.type),
                user.username,
                payload.username,
                time.monotonic() - t0,
            )
            try:
                await adapter.close()  # type: ignore[attr-defined]
            except Exception:
                pass

    from app.services.provision_wave import expand_fast_result, ready_batches, invalidate_feed

    async def _create_and_expand(panel, payload, account, gid, **kwargs):
        result = await _remote(panel, payload, account, gid, **kwargs)
        if fast and result.success:
            await expand_fast_result(panel, result)
        return result

    tasks = [
        asyncio.create_task(
            _create_and_expand(
                panel,
                payload,
                account,
                int(gid or 0),
                prefer_modify=bool((account.remote_username or "").strip())
                and account.status
                in (
                    PanelAccountStatus.active,
                    PanelAccountStatus.error,
                ),
            )
        )
        for account, panel, payload, gid in jobs
    ]
    logger.info(
        "provision start user=%s targets=%s sem=%s budget=%.1fs create_timeout=%.1fs fast=%s",
        user.username,
        n_targets,
        sem_limit,
        budget,
        create_timeout,
        fast,
    )
    # Never cancel sibling creates when the wave budget expires. A slow/broken
    # panel used to starve later slots (cancel → sticky pending → ۱۱/۲۶ پنل).
    # Keep unfinished tasks running and apply their results in background —
    # same durable path as provision_users_batch leftovers.
    leftover: list[tuple[int, asyncio.Task]] = []
    leftover_uids = {int(user.id)}
    accounts = [job[0] for job in jobs]
    async for indices in ready_batches(tasks, budget, stream=fast):
        now = datetime.now(timezone.utc)
        for index in indices:
            account, panel, payload, gid = jobs[index]
            task = tasks[index]
            if not task.done() or task.cancelled():
                result = _fail_result(_PROVISION_BUDGET_SOFT)
                if account.id and not task.done():
                    leftover.append((int(account.id), task))
            else:
                try:
                    result = task.result()
                except Exception as exc:
                    result = _fail_result(_exc_msg(exc) or "Panel error")
            coeff = coefficient_from_config(payload.config or {})
            if gid:
                account.group_id = gid
            if result.success:
                account.status = PanelAccountStatus.active
                account.remote_username = (
                    result.remote_username or payload.username or user.username
                )
                account.remote_id = result.remote_id or account.remote_id
                account.uuid = result.uuid or account.uuid
                account.links = result.links or account.links or []
                account.links_by_group = None
                got = int(result.used_traffic or 0)
                prev = int(account.used_traffic or 0)
                # Re-adding a retired config must not refund Astra volume
                account.used_traffic = max(prev, got)
                account.coeff_anchor_raw = 0
                account.coeff_anchor_weighted = 0
                account.applied_coefficient = coeff
                account.error_message = None
                account.last_sync_at = now
                panel.last_ok_at = now
            elif (result.error or "") == _PROVISION_BUDGET_SOFT:
                # Still running when budget hit — keep pending for heal, not fake error.
                # If we already have share links, treat as active so sub is not empty.
                account.remote_username = (
                    account.remote_username or payload.username or user.username
                )
                account.error_message = None
                if account.links:
                    account.status = PanelAccountStatus.active
                    account.last_sync_at = now
                else:
                    account.status = PanelAccountStatus.pending
            elif _is_timeout_err(result.error) or (
                _is_unreachable_err(result.error) and not _is_hard_down_err(result.error)
            ):
                # Panel may be up but slow — don't sticky-banner as «قطع»
                account.remote_username = (
                    account.remote_username or payload.username or user.username
                )
                account.error_message = None
                if account.links:
                    account.status = PanelAccountStatus.active
                    account.last_sync_at = now
                else:
                    account.status = PanelAccountStatus.pending
            else:
                account.status = PanelAccountStatus.error
                account.error_message = _format_remote_error(
                    panel,
                    action="ساخت کاربر",
                    err=result.error or "ایجاد در پنل ناموفق",
                    username=payload.username,
                )
        await db.commit()
        if fast:
            invalidate_feed(int(user.id))

    if leftover:
        try:
            asyncio.create_task(
                _finish_leftover_provision(leftover, leftover_uids),
                name=f"astra-prov-leftover-{int(getattr(user, 'id', 0) or 0)}",
            )
        except Exception:  # noqa: BLE001
            logger.debug(
                "schedule leftover provision user=%s n=%s failed",
                getattr(user, "username", "?"),
                len(leftover),
                exc_info=True,
            )

    # One Xray+nginx rebuild per Astra panel touched in this provision wave.
    # Callers that batch many users (group resync) pass skip_astra_rebuild and
    # rebuild once after the wave instead of N×panels times.
    if (
        not skip_astra_rebuild
        and astra_panel_ids
        and any(
            a.status == PanelAccountStatus.active and int(a.panel_id) in astra_panel_ids
            for a in accounts
        )
    ):
        try:
            from app.core.database import AsyncSessionLocal
            from app.services import astra_node as astra_node_svc

            async with AsyncSessionLocal() as sdb:
                for pid in sorted(astra_panel_ids):
                    panel_row = await sdb.get(Panel, int(pid))
                    if panel_row is None:
                        continue
                    try:
                        await astra_node_svc.rebuild_xray_config(
                            sdb, panel_row, sync_nginx=False
                        )
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "astra post-provision rebuild panel=%s failed",
                            pid,
                            exc_info=True,
                        )
                try:
                    await astra_node_svc.sync_nginx_ws_upstreams(sdb)
                except Exception:  # noqa: BLE001
                    logger.debug("astra post-provision nginx sync failed", exc_info=True)
                await sdb.commit()
        except Exception:  # noqa: BLE001
            logger.warning(
                "astra post-provision rebuild user=%s failed",
                user.username,
                exc_info=True,
            )

    # PasarGuard fast-create often returns only https://…/sub/… — expand those
    # first (scoped to this wave). Do NOT hydrate on the same long-lived session
    # after a multi-panel create wave (connection often already closed →
    # PendingRollbackError and create API looks like it failed).
    uname_safe = str(getattr(user, "username", "") or "")
    uid_safe = int(getattr(user, "id", 0) or 0)
    if any(
        a.status
        in (
            PanelAccountStatus.active,
            PanelAccountStatus.pending,
        )
        for a in accounts
    ):
        try:
            await asyncio.wait_for(
                expand_subscription_refs_for_accounts(
                    accounts, timeout=min(14.0, hydrate_budget)
                ),
                timeout=min(16.0, hydrate_budget + 2.0),
            )
            try:
                await db.commit()
            except Exception:  # noqa: BLE001
                try:
                    await db.rollback()
                except Exception:  # noqa: BLE001
                    pass
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "provision expand-sub user=%s: %s", uname_safe, _exc_msg(exc)
            )
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
        if uid_safe:
            try:
                await asyncio.wait_for(
                    hydrate_share_links_pool_safe(uid_safe),
                    timeout=max(8.0, float(hydrate_budget)),
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "provision hydrate pool-safe user=%s: %s",
                    uname_safe,
                    _exc_msg(exc),
                )

    if fast and uid_safe:
        invalidate_feed(uid_safe)

    # Don't touch expired ORM attrs after commit (MissingGreenlet under async).
    ok_n = err_n = 0
    for a in accounts:
        try:
            st = a.status
        except Exception:  # noqa: BLE001
            continue
        if st == PanelAccountStatus.active:
            ok_n += 1
        elif st == PanelAccountStatus.error:
            err_n += 1
    logger.info(
        "provision done user=%s targets=%s ok=%s err=%s total=%.2fs fast=%s",
        uname_safe,
        len(jobs),
        ok_n,
        err_n,
        time.monotonic() - t_prov,
        fast,
    )
    return accounts


async def provision_users_batch(
    db: AsyncSession,
    users: list[User],
    panels: list[tuple[Panel, dict] | tuple[Panel, dict, int]],
    *,
    create_timeout: float = 10.0,
    concurrency: int = 40,
    overall_timeout: float | None = None,
) -> dict[str, int]:
    """Provision many users × all group/panel targets in one parallel wave.

    Local PanelAccount rows are prepared in a single commit, then every remote
    create runs concurrently. Hydrate is skipped (sub/heal fills links).
    Returns {jobs, ok, err, pending}.
    """
    targets = _normalize_panel_targets(panels)
    if not users or not targets:
        return {"jobs": 0, "ok": 0, "err": 0, "pending": 0}

    t0 = time.monotonic()
    jobs: list[tuple[PanelAccount, Panel, UserPayload, User]] = []
    panel_counts: dict[int, int] = {}
    for p, _, gid in targets:
        if gid:
            panel_counts[p.id] = panel_counts.get(p.id, 0) + 1

    user_ids = [int(u.id) for u in users]
    existing_rows = await db.execute(
        select(PanelAccount).where(PanelAccount.user_id.in_(user_ids))
    )
    existing_by: dict[tuple[int, int, int], PanelAccount] = {}
    for a in existing_rows.scalars().all():
        gid = int(getattr(a, "group_id", 0) or 0)
        existing_by[(int(a.user_id), int(a.panel_id), gid)] = a

    created_any = False
    for user in users:
        uid = int(user.id)
        for panel, config, group_id in targets:
            gid = int(group_id or 0)
            key = (uid, int(panel.id), gid)
            account = existing_by.get(key)
            if account is None:
                account = PanelAccount(
                    user_id=uid,
                    panel_id=panel.id,
                    group_id=gid or None,
                    status=PanelAccountStatus.pending,
                )
                db.add(account)
                existing_by[key] = account
                created_any = True
            elif account.status == PanelAccountStatus.active:
                continue
            shared = panel_counts.get(panel.id, 0) > 1 and gid > 0
            preferred = preferred_remote_username(
                user, account, shared_panel=shared, group_id=gid or None
            )
            payload = build_user_payload(
                user,
                uuid=account.uuid,
                panel_config=config,
                remote_username=preferred,
                active_panel_count=max(1, len({int(p.id) for p, _c, _g in targets})),
            )
            jobs.append((account, panel, payload, user))

    if created_any:
        await db.flush()
    try:
        await db.commit()
    except Exception:  # noqa: BLE001
        pass
    if not jobs:
        return {"jobs": 0, "ok": 0, "err": 0, "pending": 0}

    # Snapshot ids BEFORE long HTTP — never keep the caller's DB checkout
    # open across remotes (idle asyncpg dies → flush loses every success).
    from app.core.database import AsyncSessionLocal
    from app.api.subscription import invalidate_user_feed_cache

    astra_panel_ids: set[int] = set()
    remote_jobs: list[tuple[int, Panel, UserPayload, str, int]] = []
    for account, panel, payload, user in jobs:
        aid = int(account.id)
        panel = _touch_panel_for_detach(panel)
        if panel.type == PanelType.astra:
            astra_panel_ids.add(int(panel.id))
            cfg = dict(payload.config or {})
            cfg["_astra_skip_nginx"] = True
            cfg["_astra_skip_rebuild"] = True
            payload.config = cfg
        remote_jobs.append(
            (
                aid,
                panel,
                payload,
                str(user.username or ""),
                int(user.id),
            )
        )
    # End txn AND return the pool checkout before the remote HTTP wave.
    # Callers must not use ``db`` after this function returns.
    try:
        from app.core.database import release_db_txn

        await release_db_txn(db)
    except Exception:  # noqa: BLE001
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass
    try:
        await db.close()
    except Exception:  # noqa: BLE001
        pass

    n_jobs = len(remote_jobs)
    # Remotes are HTTP-only; keep apply_sem (below) under DB pool capacity.
    sem_limit = max(12, min(int(concurrency) or 24, 48, n_jobs))
    waves = max(1, (n_jobs + sem_limit - 1) // sem_limit)
    # Never use a flat 45s ceiling — that cancelled wave-2+ and left 80+ pending.
    create_floor = max(float(create_timeout), 18.0)
    auto_budget = min(300.0, waves * create_floor + 25.0)
    if overall_timeout is not None:
        budget = max(float(overall_timeout), auto_budget * 0.9)
    else:
        budget = auto_budget
    sem = asyncio.Semaphore(sem_limit)

    async def _remote(
        panel: Panel, payload: UserPayload, astra_username: str
    ) -> AdapterResult:
        adapter = get_adapter(panel)
        panel_timeout = (
            max(float(create_timeout), 22.0)
            if panel.type == PanelType.astra
            else max(float(create_timeout), 18.0)
        )
        try:
            async with sem:
                return await asyncio.wait_for(
                    create_user_with_collision_alias(
                        adapter,
                        payload,
                        astra_username=astra_username,
                        panel_id=panel.id,
                        timeout=panel_timeout,
                        max_alias_attempts=1,
                        probe_timeout=2.0,
                    ),
                    timeout=panel_timeout + 2.0,
                )
        except asyncio.CancelledError:
            return _fail_result(_PROVISION_BUDGET_SOFT)
        except Exception as exc:  # noqa: BLE001
            return _fail_result(_exc_msg(exc) or "خطای پنل")
        finally:
            try:
                await adapter.close()  # type: ignore[attr-defined]
            except Exception:
                pass

    tasks = [
        asyncio.create_task(_remote(panel, payload, uname))
        for _aid, panel, payload, uname, _uid in remote_jobs
    ]
    logger.info(
        "bulk provision start users=%s jobs=%s sem=%s budget=%.1fs",
        len(users),
        n_jobs,
        sem_limit,
        budget,
    )
    done, _pending = await asyncio.wait(tasks, timeout=budget)

    async def _apply_one(
        account_id: int,
        panel_id: int,
        preferred: str,
        user_id: int,
        result: AdapterResult,
    ) -> str:
        try:
            async with AsyncSessionLocal() as sdb:
                acc = await sdb.get(PanelAccount, int(account_id))
                if acc is None or acc.status == PanelAccountStatus.deleted:
                    return "skip"
                now = datetime.now(timezone.utc)
                if result.success:
                    acc.status = PanelAccountStatus.active
                    acc.remote_username = (
                        result.remote_username or preferred or acc.remote_username
                    )
                    acc.remote_id = result.remote_id or acc.remote_id
                    acc.uuid = result.uuid or acc.uuid
                    if result.links:
                        acc.links = result.links
                    acc.used_traffic = max(
                        int(acc.used_traffic or 0), int(result.used_traffic or 0)
                    )
                    acc.error_message = None
                    acc.last_sync_at = now
                    panel_row = await sdb.get(Panel, int(panel_id))
                    if panel_row is not None:
                        panel_row.last_ok_at = now
                    await sdb.commit()
                    try:
                        invalidate_user_feed_cache(int(user_id))
                    except Exception:  # noqa: BLE001
                        pass
                    return "ok"
                if (result.error or "") == _PROVISION_BUDGET_SOFT or _is_timeout_err(
                    result.error
                ) or (
                    _is_unreachable_err(result.error)
                    and not _is_hard_down_err(result.error)
                ):
                    acc.remote_username = acc.remote_username or preferred
                    acc.error_message = None
                    if acc.links:
                        acc.status = PanelAccountStatus.active
                        acc.last_sync_at = now
                        await sdb.commit()
                        return "ok"
                    acc.status = PanelAccountStatus.pending
                    await sdb.commit()
                    return "pend"
                acc.status = PanelAccountStatus.error
                # Resolve panel for readable error (may be detached from outer scope).
                panel_row = None
                try:
                    from app.models.panel import Panel as _Panel

                    panel_row = await sdb.get(_Panel, int(panel_id))
                except Exception:  # noqa: BLE001
                    panel_row = None
                acc.error_message = _format_remote_error(
                    panel_row,
                    action="ساخت کاربر",
                    err=result.error or "ایجاد در پنل ناموفق",
                    username=preferred,
                )
                await sdb.commit()
                return "err"
        except Exception:  # noqa: BLE001
            logger.debug(
                "batch apply account=%s failed", account_id, exc_info=True
            )
            return "err"

    ok_n = 0
    err_n = 0
    pend_n = 0
    leftover: list[tuple[int, asyncio.Task]] = []
    leftover_uids: set[int] = set()
    apply_coros = []
    for (aid, panel, payload, uname, uid), task in zip(remote_jobs, tasks):
        preferred = (payload.username or uname or "").strip()
        if task not in done:
            pend_n += 1
            leftover.append((int(aid), task))
            leftover_uids.add(int(uid))
            continue
        try:
            result = task.result()
        except Exception as exc:  # noqa: BLE001
            result = _fail_result(_exc_msg(exc) or "خطای پنل")
        apply_coros.append(
            _apply_one(int(aid), int(panel.id), preferred, int(uid), result)
        )

    if apply_coros:
        # Parallel short DB writes — keep pool moving.
        apply_sem = asyncio.Semaphore(8)

        async def _gated(coro):
            async with apply_sem:
                return await coro

        applied = await asyncio.gather(
            *[_gated(c) for c in apply_coros], return_exceptions=True
        )
        for item in applied:
            if item == "ok":
                ok_n += 1
            elif item == "pend":
                pend_n += 1
            elif item == "err":
                err_n += 1

    if astra_panel_ids and ok_n:
        try:
            from app.services import astra_node as astra_node_svc

            async with AsyncSessionLocal() as sdb:
                for pid in sorted(astra_panel_ids):
                    panel_row = await sdb.get(Panel, int(pid))
                    if panel_row is None:
                        continue
                    try:
                        await astra_node_svc.rebuild_xray_config(
                            sdb, panel_row, sync_nginx=False
                        )
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "astra post-batch rebuild panel=%s failed",
                            pid,
                            exc_info=True,
                        )
                try:
                    await astra_node_svc.sync_nginx_ws_upstreams(sdb)
                except Exception:  # noqa: BLE001
                    logger.debug(
                        "astra post-batch nginx sync failed", exc_info=True
                    )
                await sdb.commit()
        except Exception:  # noqa: BLE001
            logger.warning("astra post-batch rebuild failed", exc_info=True)

    if leftover:
        asyncio.create_task(
            _finish_leftover_provision(leftover, leftover_uids),
            name="astra-prov-leftover",
        )
    logger.info(
        "bulk provision wave users=%s jobs=%s ok=%s err=%s leftover=%s dt=%.2fs",
        len(users),
        n_jobs,
        ok_n,
        err_n,
        pend_n,
        time.monotonic() - t0,
    )
    return {"jobs": n_jobs, "ok": ok_n, "err": err_n, "pending": pend_n}


async def _finish_leftover_provision(
    leftover: list[tuple[int, asyncio.Task]],
    user_ids: set[int],
) -> None:
    """Write each leftover result as soon as it finishes so the sub updates live."""
    from app.core.database import AsyncSessionLocal
    from app.api.subscription import invalidate_user_feed_cache

    if not leftover:
        return

    async def _write_one(account_id: int, task: asyncio.Task) -> None:
        try:
            raw = await task
        except asyncio.CancelledError:
            raw = _fail_result(_PROVISION_BUDGET_SOFT)
        except Exception as exc:  # noqa: BLE001
            raw = exc
        try:
            async with AsyncSessionLocal() as db:
                acc = await db.get(PanelAccount, account_id)
                if acc is None or acc.status == PanelAccountStatus.deleted:
                    return
                uid = int(acc.user_id)
                if isinstance(raw, Exception):
                    # Soft/transient — keep pending so heal can finish the slot.
                    msg = _exc_msg(raw)[:300]
                    if _is_timeout_err(msg) or "cancel" in msg.lower():
                        acc.status = PanelAccountStatus.pending
                        acc.error_message = None
                    else:
                        panel_row = None
                        try:
                            from app.models.panel import Panel as _Panel

                            panel_row = await db.get(_Panel, int(acc.panel_id))
                        except Exception:  # noqa: BLE001
                            panel_row = None
                        acc.status = PanelAccountStatus.error
                        acc.error_message = _format_remote_error(
                            panel_row,
                            action="ساخت کاربر",
                            err=msg or "خطای پنل",
                            username=acc.remote_username,
                        )
                else:
                    result = (
                        raw if isinstance(raw, AdapterResult) else _fail_result("خطای پنل")
                    )
                    if result.success:
                        now = datetime.now(timezone.utc)
                        acc.status = PanelAccountStatus.active
                        acc.remote_username = (
                            result.remote_username or acc.remote_username
                        )
                        acc.remote_id = result.remote_id or acc.remote_id
                        acc.uuid = result.uuid or acc.uuid
                        if result.links:
                            acc.links = result.links
                        acc.used_traffic = max(
                            int(acc.used_traffic or 0), int(result.used_traffic or 0)
                        )
                        acc.error_message = None
                        acc.last_sync_at = now
                    elif (result.error or "") == _PROVISION_BUDGET_SOFT or _is_timeout_err(
                        result.error
                    ):
                        acc.status = PanelAccountStatus.pending
                        acc.error_message = None
                    else:
                        panel_row = None
                        try:
                            from app.models.panel import Panel as _Panel

                            panel_row = await db.get(_Panel, int(acc.panel_id))
                        except Exception:  # noqa: BLE001
                            panel_row = None
                        acc.status = PanelAccountStatus.error
                        acc.error_message = _format_remote_error(
                            panel_row,
                            action="ساخت کاربر",
                            err=result.error or "ایجاد در پنل ناموفق",
                            username=acc.remote_username or result.remote_username,
                        )
                await db.commit()
                try:
                    invalidate_user_feed_cache(uid)
                except Exception:  # noqa: BLE001
                    pass
        except Exception:  # noqa: BLE001
            logger.exception("leftover write account=%s failed", account_id)

    await asyncio.gather(
        *[_write_one(aid, t) for aid, t in leftover],
        return_exceptions=True,
    )
    logger.info("leftover provision done n=%s users=%s", len(leftover), len(user_ids))


async def probe_unique_panels(
    panels: list[Panel],
    *,
    timeout: float = 3.2,
) -> dict[int, tuple[str, str]]:
    """Parallel live-check. Astra local is always ok. Returns id → (ok|soft|down, err)."""
    uniq: dict[int, Panel] = {}
    for p in panels:
        if p is None:
            continue
        uniq[int(p.id)] = p
    if not uniq:
        return {}

    async def _one(panel: Panel) -> tuple[int, str, str]:
        if panel.type == PanelType.astra:
            return int(panel.id), "ok", ""
        state, err = await _probe_panel_alive(panel, timeout)
        return int(panel.id), state, err

    tasks = [asyncio.create_task(_one(p)) for p in uniq.values()]
    done, pending = await asyncio.wait(tasks, timeout=timeout + 0.8)
    for t in pending:
        t.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    out: dict[int, tuple[str, str]] = {
        pid: ("down", "timeout تست اتصال") for pid in uniq
    }
    for t in done:
        try:
            pid, state, err = t.result()
            out[int(pid)] = (state, err or "")
        except Exception:  # noqa: BLE001
            pass
    return out


_account_prov_sem: asyncio.Semaphore | None = None


def _get_account_prov_sem() -> asyncio.Semaphore:
    """Cap concurrent creates — pool-safe sessions (open → HTTP → close).

    Pool is 16+8 — keep below ~24 so usage/freeze still get connections, but
    high enough that a 9–14 panel create wave finishes before the 50k backlog
    starves brand-new sales.
    """
    global _account_prov_sem
    if _account_prov_sem is None:
        _account_prov_sem = asyncio.Semaphore(20)
    return _account_prov_sem


def _touch_panel_for_detach(panel: Panel, db: AsyncSession | None = None) -> Panel:
    """Force-load attrs so get_adapter works after the session closes.

    Critical: ``Session.rollback()`` expires instances even with
    ``expire_on_commit=False``. If we only *read* attrs then rollback, the
    next ``panel.password`` access tries to refresh and raises
    ``MissingGreenlet`` / ``DetachedInstanceError`` — usage pull then reports
    success=0 forever while the remote panel already has real traffic.
    Expunge (or make_transient) after loading so attrs stay in memory.
    """
    _ = (
        panel.id,
        panel.type,
        panel.name,
        panel.is_active,
        getattr(panel, "base_url", None),
        getattr(panel, "url", None),
        getattr(panel, "username", None),
        getattr(panel, "password", None),
        getattr(panel, "api_token", None),
        getattr(panel, "token", None),
        getattr(panel, "worker_id", None),
        dict(getattr(panel, "meta", None) or {}),
    )
    if db is not None:
        try:
            db.expunge(panel)
        except Exception:  # noqa: BLE001
            try:
                from sqlalchemy.orm import make_transient

                make_transient(panel)
            except Exception:  # noqa: BLE001
                pass
    return panel


async def _provision_account_now(account_id: int) -> bool:
    """Create one remote account without holding a pool connection during HTTP.

    Load → close session → remote create/expand → short apply session.
    Never deletes rows; only updates status/links on the existing account.
    """
    from app.adapters.http_utils import (
        expand_subscription_links,
        is_share_link,
        is_subscription_ref,
        make_client,
    )
    from app.api.subscription import invalidate_user_feed_cache
    from app.core.database import AsyncSessionLocal

    async with _get_account_prov_sem():
        try:
            job: dict | None = None
            async with AsyncSessionLocal() as db:
                result = await db.execute(
                    select(PanelAccount)
                    .where(PanelAccount.id == int(account_id))
                    .options(
                        selectinload(PanelAccount.panel),
                        selectinload(PanelAccount.user),
                    )
                )
                acc = result.scalar_one_or_none()
                if acc is None or acc.status == PanelAccountStatus.deleted:
                    return False
                if acc.status == PanelAccountStatus.active:
                    from app.adapters.http_utils import is_share_link as _isl_early

                    if any(
                        _isl_early(str(x)) for x in (acc.links or []) if x
                    ):
                        return True
                    # active+/sub-only — keep going so expand can finish the chip.
                # Intentional freeze marks — never re-create as live remotes.
                if (acc.error_message or "").startswith("ASTRA_QUOTA_FROZEN"):
                    return False
                user = acc.user
                panel = acc.panel
                uid = int(acc.user_id)
                if user is not None and user.status in (
                    UserStatus.limited,
                    UserStatus.expired,
                    UserStatus.disabled,
                ):
                    # Sale over — leave freeze path; don't mint new remotes.
                    return False
                if user is None or panel is None or not bool(
                    getattr(panel, "is_active", True)
                ):
                    acc.status = PanelAccountStatus.error
                    acc.error_message = "پنل در دسترس نیست"
                    await db.commit()
                    invalidate_user_feed_cache(uid)
                    return False
                # Proof of a live remote — username alone is not enough.
                has_remote_proof = bool(
                    (acc.remote_id or "").strip()
                    or (acc.uuid or "").strip()
                    or any(str(x).strip() for x in (acc.links or []) if x)
                )
                try:
                    from app.core.panel_circuit import panel_circuit_open

                    if panel_circuit_open(int(panel.id)) and has_remote_proof:
                        # Fail-fast only when we already have a remote to retry later.
                        # Brand-new pending (no rid/uuid/links) must still try once —
                        # otherwise circuit leaves ۵/۹ chips forever on healthy panels.
                        return False
                except Exception:  # noqa: BLE001
                    pass
                cfg: dict = {}
                gid = int(getattr(acc, "group_id", 0) or 0)
                if gid:
                    gp = (
                        await db.execute(
                            select(GroupPanel).where(
                                GroupPanel.group_id == gid,
                                GroupPanel.panel_id == int(acc.panel_id),
                            )
                        )
                    ).scalar_one_or_none()
                    if gp is not None:
                        cfg = dict(gp.config or {})
                same_panel = 0
                if gid:
                    n = await db.execute(
                        select(func.count())
                        .select_from(PanelAccount)
                        .where(
                            PanelAccount.user_id == uid,
                            PanelAccount.panel_id == int(acc.panel_id),
                            PanelAccount.status != PanelAccountStatus.deleted,
                        )
                    )
                    same_panel = int(n.scalar() or 0)
                live_panels = await db.execute(
                    select(func.count(func.distinct(PanelAccount.panel_id)))
                    .select_from(PanelAccount)
                    .where(
                        PanelAccount.user_id == uid,
                        PanelAccount.status.in_(
                            (
                                PanelAccountStatus.active,
                                PanelAccountStatus.error,
                                PanelAccountStatus.pending,
                            )
                        ),
                    )
                )
                active_panel_n = max(1, int(live_panels.scalar() or 1))
                preferred = preferred_remote_username(
                    user,
                    acc,
                    shared_panel=same_panel > 1 and bool(gid),
                    group_id=gid or None,
                )
                payload = build_user_payload(
                    user,
                    uuid=acc.uuid,
                    panel_config=cfg,
                    remote_username=preferred,
                    active_panel_count=active_panel_n,
                )
                # Freeze before commit/session-close — rollback-on-return would
                # otherwise DetachedInstanceError on get_adapter(panel).
                job = {
                    "account_id": int(acc.id),
                    "user_id": uid,
                    "panel": _freeze_panel_for_bg(panel),
                    "payload": payload,
                    "astra_username": str(user.username or ""),
                    "remote_id": (acc.remote_id or "").strip() or None,
                    "remote_username": (acc.remote_username or "").strip() or None,
                    "uuid": (acc.uuid or "").strip() or None,
                    "group_id": int(gid) if gid else None,
                    "prev_used": int(acc.used_traffic or 0),
                    # Username alone is NOT proof of a live remote — sticky
                    # pending rows often keep a preferred name with rid/links
                    # empty, which used to skip create forever (modify-only).
                    "has_remote": bool(
                        (acc.remote_id or "").strip()
                        or (acc.uuid or "").strip()
                        or any(
                            str(x).strip()
                            for x in (acc.links or [])
                            if x and str(x).strip()
                        )
                    ),
                }
                await db.commit()
            # Session closed → connection returned before remote HTTP.

            assert job is not None
            panel = job["panel"]
            payload = job["payload"]
            uid = int(job["user_id"])
            adapter = get_adapter(panel)
            # PasarGuard/Sanaei under worker load often need >18s; short
            # timeouts left sticky pending on live panels (۵/۹ chips).
            ptype = getattr(panel, "type", None)
            if ptype == PanelType.astra:
                panel_timeout = 22.0
            elif ptype == PanelType.sanaei:
                # Worker miss + local create on overloaded 3x-UI often needs 50s+.
                panel_timeout = 55.0
            else:
                panel_timeout = 22.0
            try:
                # Heal/edit: modify every known name first — never mint _p* twins
                # when the live remote already exists under _g* / base.
                res = await _modify_user_all_names(
                    adapter,
                    payload,
                    astra_username=job["astra_username"],
                    panel_id=int(panel.id),
                    group_id=job.get("group_id"),
                    remote_username=job.get("remote_username"),
                    remote_id=job.get("remote_id"),
                    uuid=job.get("uuid"),
                    timeout=panel_timeout,
                )
                if (not res.success) and (
                    (not job.get("has_remote"))
                    or _is_not_found_err(res.error)
                ):
                    res = await asyncio.wait_for(
                        create_user_with_collision_alias(
                            adapter,
                            payload,
                            astra_username=job["astra_username"],
                            panel_id=panel.id,
                            timeout=panel_timeout,
                            max_alias_attempts=1,
                            probe_timeout=3.0,
                        ),
                        timeout=panel_timeout + 2.0,
                    )
            except Exception as exc:  # noqa: BLE001
                res = _fail_result(_exc_msg(exc) or "خطای پنل")
            finally:
                try:
                    await adapter.close()  # type: ignore[attr-defined]
                except Exception:
                    pass

            links: list[str] = []
            if res.success:
                links = [str(x).strip() for x in (res.links or []) if x]
                if links and (
                    any(is_subscription_ref(x) for x in links)
                    or not any(is_share_link(x) for x in links)
                ):
                    try:
                        # Absolute https://…/sub/… uses bare client inside expand.
                        expanded = await asyncio.wait_for(
                            expand_subscription_links(None, links),
                            timeout=14.0,
                        )
                        shares = [x for x in (expanded or []) if is_share_link(x)]
                        if not shares:
                            client = make_client(
                                panel.base_url,
                                bool((panel.meta or {}).get("verify_ssl", False)),
                                timeout=10.0,
                                xhr=False,
                            )
                            try:
                                expanded = await asyncio.wait_for(
                                    expand_subscription_links(client, links),
                                    timeout=12.0,
                                )
                            finally:
                                await client.aclose()
                            shares = [
                                x for x in (expanded or []) if is_share_link(x)
                            ]
                        if shares:
                            links = shares
                    except Exception:  # noqa: BLE001
                        pass
                if not any(is_share_link(x) for x in links):
                    adapter2 = get_adapter(panel)
                    try:
                        extra = await asyncio.wait_for(
                            adapter2.get_usage(  # type: ignore[call-arg]
                                payload.username,
                                job.get("remote_id") or payload.username,
                                expand_links=True,
                            ),
                            timeout=12.0,
                        )
                        if extra.success:
                            shares = [
                                str(x).strip()
                                for x in (extra.links or [])
                                if x and is_share_link(str(x))
                            ]
                            if shares:
                                links = shares
                        if not any(is_share_link(x) for x in links):
                            try:
                                sub = await asyncio.wait_for(
                                    adapter2.get_subscription_links(  # type: ignore[attr-defined]
                                        payload.username,
                                        job.get("remote_id") or payload.username,
                                    ),
                                    timeout=10.0,
                                )
                                if sub.success:
                                    shares = [
                                        str(x).strip()
                                        for x in (sub.links or [])
                                        if x and is_share_link(str(x))
                                    ]
                                    if shares:
                                        links = shares
                            except Exception:  # noqa: BLE001
                                pass
                    except TypeError:
                        pass
                    except Exception:  # noqa: BLE001
                        pass
                    finally:
                        try:
                            await adapter2.close()  # type: ignore[attr-defined]
                        except Exception:
                            pass

            async with AsyncSessionLocal() as db:
                result = await db.execute(
                    select(PanelAccount)
                    .where(PanelAccount.id == int(job["account_id"]))
                    .options(selectinload(PanelAccount.panel))
                )
                acc = result.scalar_one_or_none()
                if acc is None or acc.status == PanelAccountStatus.deleted:
                    return False
                now = datetime.now(timezone.utc)
                panel_row = acc.panel
                if res.success:
                    shares_ok = any(
                        is_share_link(str(x)) for x in (links or []) if x
                    )
                    acc.remote_username = (
                        res.remote_username
                        or payload.username
                        or job["astra_username"]
                    )
                    acc.remote_id = res.remote_id or acc.remote_id
                    acc.uuid = res.uuid or acc.uuid
                    if links:
                        acc.links = links
                    acc.used_traffic = max(
                        int(acc.used_traffic or 0),
                        int(job["prev_used"]),
                        int(res.used_traffic or 0),
                    )
                    acc.last_sync_at = now
                    if shares_ok:
                        acc.status = PanelAccountStatus.active
                        acc.error_message = None
                        if panel_row is not None:
                            panel_row.last_ok_at = now
                        await db.commit()
                        invalidate_user_feed_cache(uid)
                        return True
                    # Create/modify returned ok but no usable share links —
                    # keep pending so drain/heal retries expand/create.
                    acc.status = PanelAccountStatus.pending
                    acc.error_message = "ساخت شد ولی لینک اشتراک خالی است"
                    await db.commit()
                    invalidate_user_feed_cache(uid)
                    return False
                if _is_timeout_err(res.error) or (
                    _is_unreachable_err(res.error)
                    and not _is_hard_down_err(res.error)
                ):
                    acc.remote_username = (
                        acc.remote_username
                        or payload.username
                        or job["astra_username"]
                    )
                    if acc.links or links:
                        if links:
                            acc.links = links
                        if any(is_share_link(str(x)) for x in (acc.links or []) if x):
                            acc.status = PanelAccountStatus.active
                            acc.error_message = None
                            acc.last_sync_at = now
                        else:
                            acc.status = PanelAccountStatus.pending
                            acc.error_message = (res.error or "")[:240] or None
                    else:
                        acc.status = PanelAccountStatus.pending
                        # Keep reason — blank err made sticky panels look healthy.
                        acc.error_message = (res.error or "timeout/unreachable")[:240]
                    await db.commit()
                    invalidate_user_feed_cache(uid)
                    return False
                acc.status = PanelAccountStatus.error
                acc.error_message = _format_remote_error(
                    panel_row or panel,
                    action="ساخت کاربر",
                    err=res.error or "ایجاد در پنل ناموفق",
                    username=payload.username,
                )
                await db.commit()
                invalidate_user_feed_cache(uid)
                return False
        except Exception:  # noqa: BLE001
            logger.exception("provision account=%s failed", account_id)
            return False


def start_account_provisions(account_ids: list[int]) -> list[asyncio.Task]:
    """Fire independent creates that survive the HTTP request."""
    tasks: list[asyncio.Task] = []
    for aid in account_ids:
        if not aid:
            continue
        tasks.append(
            asyncio.create_task(
                _provision_account_now(int(aid)),
                name=f"astra-acc-prov-{aid}",
            )
        )
    return tasks


async def provision_users_now(
    db: AsyncSession,
    users: list[User],
    panels: list[tuple[Panel, dict] | tuple[Panel, dict, int]],
    *,
    wait: float | None = None,
) -> dict[str, int]:
    """Provision remotes so the new user's sub is not empty (status+promo only).

    Interactive create (1–2 users): one parallel ``provision_user_on_panels``
    wave per user — waits for creates + /sub expand. The old 2.5s queue behind
    a tiny global semaphore left category buyers with 30+ pending rows.

    Bulk create: still enqueue independent tasks, but wait longer for a first wave.
    """
    targets = _normalize_panel_targets(panels)
    if not users or not targets:
        return {"ok": 0, "err": 0, "down": 0, "pending": 0}

    user_ids = [int(u.id) for u in users]

    # ── Fast path: single/dual user create must land configs before API returns
    if len(users) <= 2:
        budget = (
            float(wait)
            if wait is not None
            else min(90.0, max(32.0, 14.0 + 2.2 * len(targets)))
        )
        astra_pids = {
            int(p.id)
            for p, _, _ in targets
            if getattr(p, "type", None) == PanelType.astra
        }
        for user in users:
            try:
                await provision_user_on_panels(
                    db,
                    user,
                    targets,
                    fast=True,
                    overall_timeout=budget,
                    skip_astra_rebuild=True,
                )
            except Exception:  # noqa: BLE001
                logger.exception(
                    "provision_users_now sync failed user=%s",
                    getattr(user, "username", "?"),
                )
                try:
                    await db.rollback()
                except Exception:  # noqa: BLE001
                    pass
        if astra_pids:
            try:
                from app.core.database import AsyncSessionLocal
                from app.services import astra_node as astra_node_svc

                async with AsyncSessionLocal() as sdb:
                    for pid in sorted(astra_pids):
                        panel_row = await sdb.get(Panel, int(pid))
                        if panel_row is None:
                            continue
                        try:
                            await astra_node_svc.rebuild_xray_config(
                                sdb, panel_row, sync_nginx=False
                            )
                        except Exception:  # noqa: BLE001
                            logger.warning(
                                "provision_users_now astra rebuild panel=%s failed",
                                pid,
                                exc_info=True,
                            )
                    try:
                        await astra_node_svc.sync_nginx_ws_upstreams(sdb)
                    except Exception:  # noqa: BLE001
                        pass
                    await sdb.commit()
            except Exception:  # noqa: BLE001
                logger.warning(
                    "provision_users_now astra rebuild wave failed", exc_info=True
                )
        # Expand /sub refs → real share links before the API returns.
        for uid in user_ids:
            try:
                await hydrate_share_links_pool_safe(int(uid))
            except Exception:  # noqa: BLE001
                logger.debug(
                    "provision_users_now hydrate user=%s failed", uid, exc_info=True
                )

        # Anything still pending/error → background finish (does not block UI)
        try:
            rows = await db.execute(
                select(PanelAccount.id).where(
                    PanelAccount.user_id.in_(user_ids),
                    PanelAccount.status.in_(
                        (PanelAccountStatus.pending, PanelAccountStatus.error)
                    ),
                )
            )
            leftover = [int(r[0]) for r in rows.all() if r[0]]
            if leftover:
                start_account_provisions(leftover)
        except Exception:  # noqa: BLE001
            logger.debug("provision_users_now leftover enqueue failed", exc_info=True)

        ok = err = pending = 0
        try:
            db.expire_all()
            accs = await db.execute(
                select(PanelAccount.status).where(PanelAccount.user_id.in_(user_ids))
            )
            for (st,) in accs.all():
                if st == PanelAccountStatus.active:
                    ok += 1
                elif st == PanelAccountStatus.error:
                    err += 1
                elif st == PanelAccountStatus.pending:
                    pending += 1
        except Exception:  # noqa: BLE001
            pass
        try:
            from app.api.subscription import invalidate_user_feed_cache

            invalidate_user_feed_cache(*user_ids)
        except Exception:  # noqa: BLE001
            pass
        logger.info(
            "provision_users_now sync users=%s targets=%s ok=%s err=%s pending=%s budget=%.1f",
            len(users),
            len(targets),
            ok,
            err,
            pending,
            budget,
        )
        return {"ok": ok, "err": err, "down": 0, "pending": pending}

    # ── Bulk path: prepare rows then concurrent background creates
    n = await ensure_pending_panel_accounts(db, users, targets)
    for attempt in range(8):
        try:
            await db.commit()
            break
        except OperationalError as exc:
            msg = str(exc).lower()
            if "locked" not in msg and "busy" not in msg:
                raise
            if attempt >= 7:
                await db.rollback()
                n = await ensure_pending_panel_accounts(db, users, targets)
                await db.commit()
                break
            await asyncio.sleep(0.15 * (attempt + 1))
        except Exception:  # noqa: BLE001
            logger.exception("provision_users_now commit failed")
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
            n = await ensure_pending_panel_accounts(db, users, targets)
            await db.commit()
            break

    rows = await db.execute(
        select(PanelAccount.id).where(
            PanelAccount.user_id.in_(user_ids),
            PanelAccount.status.in_(
                (PanelAccountStatus.pending, PanelAccountStatus.error)
            ),
        )
    )
    account_ids = [int(r[0]) for r in rows.all() if r[0]]
    tasks = start_account_provisions(account_ids)
    # wait=0 → fire-and-forget (bulk API returns sub links immediately).
    wait_s = (
        float(wait)
        if wait is not None
        else min(45.0, max(8.0, 0.35 * max(1, len(account_ids))))
    )
    if tasks and wait_s > 0:
        await asyncio.wait(tasks, timeout=wait_s)
    ok = 0
    err = 0
    pending = 0
    db.expire_all()
    accs = await db.execute(
        select(PanelAccount.status).where(PanelAccount.user_id.in_(user_ids))
    )
    for (st,) in accs.all():
        if st == PanelAccountStatus.active:
            ok += 1
        elif st == PanelAccountStatus.error:
            err += 1
        elif st == PanelAccountStatus.pending:
            pending += 1
    try:
        from app.api.subscription import invalidate_user_feed_cache

        invalidate_user_feed_cache(*user_ids)
    except Exception:  # noqa: BLE001
        pass
    logger.info(
        "provision_users_now users=%s queued=%s prepared=%s ok=%s err=%s pending=%s",
        len(users),
        len(account_ids),
        n,
        ok,
        err,
        pending,
    )
    return {"ok": ok, "err": err, "down": 0, "pending": pending}


async def user_coverage_gaps(
    db: AsyncSession,
    user: User,
    *,
    include_empty_links: bool = True,
) -> list[tuple[Panel, dict, int]]:
    """Return (panel, cfg, group_id) slots the user should have but is missing live.

    Always covers missing/deleted rows. With ``include_empty_links`` also
    error/pending/active rows that have no share links (post-outage recovery).
    """
    from app.adapters.http_utils import is_share_link

    gids = [int(g.id) for g in (user.groups or []) if getattr(g, "id", None)]
    if not gids:
        ug = await db.execute(
            select(UserGroup.group_id).where(UserGroup.user_id == user.id)
        )
        gids = [int(r[0]) for r in ug.all() if r[0] is not None]
    if not gids:
        return []
    targets = await resolve_panels_for_groups(db, gids)
    if not targets:
        return []

    # Ensure accounts are loaded
    if not hasattr(user, "panel_accounts") or user.panel_accounts is None:
        acc_q = await db.execute(
            select(PanelAccount).where(PanelAccount.user_id == user.id)
        )
        user.panel_accounts = list(acc_q.scalars().all())

    by_key: dict[tuple[int, int], PanelAccount] = {}
    legacy: dict[int, PanelAccount] = {}
    for a in user.panel_accounts or []:
        gid = int(getattr(a, "group_id", 0) or 0)
        if gid:
            by_key[(int(a.panel_id), gid)] = a
        else:
            legacy[int(a.panel_id)] = a

    gaps: list[tuple[Panel, dict, int]] = []
    for panel, cfg, gid in targets:
        key = (int(panel.id), int(gid))
        acc = by_key.get(key) or legacy.get(int(panel.id))
        if acc is None or acc.status == PanelAccountStatus.deleted:
            gaps.append((panel, cfg, int(gid)))
            continue
        if not include_empty_links:
            continue
        shares = [
            str(x).strip()
            for x in (acc.links or [])
            if x and is_share_link(str(x))
        ]
        if not shares and acc.status in (
            PanelAccountStatus.error,
            PanelAccountStatus.pending,
            PanelAccountStatus.active,
        ):
            # Active-with-empty often means wipe/failure during outage
            if acc.status == PanelAccountStatus.active:
                acc.status = PanelAccountStatus.pending
                acc.error_message = None
            gaps.append((panel, cfg, int(gid)))
    return gaps


async def heal_user_coverage(
    db: AsyncSession,
    user: User,
    *,
    wait: float = 12.0,
    include_empty_links: bool = True,
) -> int:
    """Provision every missing group×panel slot for one user; freeze if limited.

    Prefer ``heal_user_coverage_pool_safe`` from background loops — this variant
    may keep ``db`` checked out while briefly waiting on provision tasks.

    Never CREATE remotes for limited/expired/disabled — that left live configs
    on main panels after the sale ended when freeze briefly failed.
    """
    if user.status in (
        UserStatus.limited,
        UserStatus.expired,
        UserStatus.disabled,
    ):
        try:
            await sync_modify_user(
                db,
                user,
                skip_nginx_sync=True,
                freeze_fast=False,
                remote_timeout=12,
            )
        except Exception:  # noqa: BLE001
            logger.warning(
                "heal freeze-only user=%s failed", user.username, exc_info=True
            )
        return 0

    gaps = await user_coverage_gaps(
        db, user, include_empty_links=include_empty_links
    )
    if not gaps:
        return 0
    # Full target set (not only gaps) so ensure_pending + revive deleted works
    gids = [int(g.id) for g in (user.groups or []) if getattr(g, "id", None)]
    if not gids:
        ug = await db.execute(
            select(UserGroup.group_id).where(UserGroup.user_id == user.id)
        )
        gids = [int(r[0]) for r in ug.all() if r[0] is not None]
    panels = await resolve_panels_for_groups(db, gids)
    if not panels:
        return 0
    # Queue remotes in pool-safe tasks. Allow a real wait so healthy panels
    # finish in-wave; leftovers keep running (no sibling cancel).
    await provision_users_now(db, [user], panels, wait=min(float(wait), 45.0))
    try:
        await hydrate_share_links_pool_safe(int(user.id))
    except Exception:  # noqa: BLE001
        logger.debug("heal hydrate user=%s failed", user.username, exc_info=True)
    logger.info(
        "healed coverage user=%s gaps=%s targets=%s status=%s",
        user.username,
        len(gaps),
        len(panels),
        getattr(user.status, "value", user.status),
    )
    return len(gaps)


async def apply_user_group_changes_background(
    user_id: int,
    *,
    removed_group_ids: list[int] | None = None,
    added_group_ids: list[int] | None = None,
) -> None:
    """After admin edit: delete remotes for removed groups, provision added, hydrate.

    Runs outside the request DB session so long panel HTTP cannot kill the
    admin ``commit`` (that was the und2 edit 500 / PendingRollbackError).
    """
    from app.core.database import AsyncSessionLocal
    from app.api.subscription import invalidate_user_feed_cache

    uid = int(user_id)
    removed = [int(x) for x in (removed_group_ids or []) if x]
    added = [int(x) for x in (added_group_ids or []) if x]
    try:
        if removed:
            async with AsyncSessionLocal() as db:
                result = await db.execute(
                    select(User)
                    .where(User.id == uid)
                    .options(
                        selectinload(User.panel_accounts).selectinload(
                            PanelAccount.panel
                        ),
                        selectinload(User.groups),
                    )
                )
                user = result.scalar_one_or_none()
                if user is not None:
                    await sync_delete_user_group_accounts(
                        db, user, removed, fast=True
                    )
                    await db.commit()

        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(User)
                .where(User.id == uid)
                .options(
                    selectinload(User.panel_accounts).selectinload(
                        PanelAccount.panel
                    ),
                    selectinload(User.groups),
                )
            )
            user = result.scalar_one_or_none()
            if user is None:
                return
            gids = [
                int(g.id) for g in (user.groups or []) if getattr(g, "id", None)
            ]
            if not gids:
                ug = await db.execute(
                    select(UserGroup.group_id).where(UserGroup.user_id == uid)
                )
                gids = [int(r[0]) for r in ug.all() if r[0] is not None]
            panels = await resolve_panels_for_groups(db, gids) if gids else []
            gaps = _filter_provision_gaps(user, panels) if panels else []
            if added:
                added_set = set(added)
                gaps_added = [t for t in gaps if int(t[2]) in added_set]
                if gaps_added:
                    gaps = gaps_added
            if gaps:
                await provision_user_on_panels(
                    db,
                    user,
                    gaps,
                    fast=True,
                    overall_timeout=90.0,
                )
                await db.commit()

        try:
            await hydrate_share_links_pool_safe(uid)
        except Exception:  # noqa: BLE001
            logger.debug(
                "bg group-edit hydrate user_id=%s failed", uid, exc_info=True
            )
        try:
            await refresh_usage_pool_safe(uid, force=True, quick=True)
        except Exception:  # noqa: BLE001
            logger.debug(
                "bg group-edit usage user_id=%s failed", uid, exc_info=True
            )
        try:
            invalidate_user_feed_cache(uid)
        except Exception:  # noqa: BLE001
            pass
        logger.info(
            "bg group-edit done user_id=%s removed=%s added=%s",
            uid,
            len(removed),
            len(added),
        )
    except Exception:  # noqa: BLE001
        logger.exception("bg group-edit failed user_id=%s", uid)


async def heal_user_coverage_pool_safe(
    user_id: int,
    *,
    wait: float = 12.0,
    include_empty_links: bool = True,
) -> int:
    """Like heal_user_coverage but never holds a pool connection during remote I/O.

    Does not delete any rows — only ensures pending/active accounts and links.
    """
    from app.core.database import AsyncSessionLocal

    gap_n = 0
    account_ids: list[int] = []
    freeze_status: UserStatus | None = None
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(User)
            .where(User.id == int(user_id))
            .options(
                selectinload(User.groups),
                selectinload(User.panel_accounts).selectinload(PanelAccount.panel),
            )
        )
        user = result.scalar_one_or_none()
        if user is None:
            return 0
        gaps = await user_coverage_gaps(
            db, user, include_empty_links=include_empty_links
        )
        if not gaps:
            return 0
        gap_n = len(gaps)
        gids = [int(g.id) for g in (user.groups or []) if getattr(g, "id", None)]
        if not gids:
            ug = await db.execute(
                select(UserGroup.group_id).where(UserGroup.user_id == user.id)
            )
            gids = [int(r[0]) for r in ug.all() if r[0] is not None]
        panels = await resolve_panels_for_groups(db, gids) if gids else []
        if not panels:
            return 0
        await ensure_pending_panel_accounts(db, [user], panels)
        await db.commit()
        rows = await db.execute(
            select(PanelAccount.id).where(
                PanelAccount.user_id == int(user_id),
                PanelAccount.status.in_(
                    (PanelAccountStatus.pending, PanelAccountStatus.error)
                ),
            )
        )
        account_ids = [int(r[0]) for r in rows.all() if r[0]]
        freeze_status = user.status
    # Session closed before waiting on remotes.

    if account_ids:
        tasks = start_account_provisions(account_ids)
        if tasks:
            await asyncio.wait(tasks, timeout=max(0.2, float(wait)))

    try:
        await hydrate_share_links_pool_safe(int(user_id))
    except Exception:  # noqa: BLE001
        logger.debug(
            "heal pool-safe hydrate user_id=%s failed", user_id, exc_info=True
        )

    if freeze_status in (
        UserStatus.limited,
        UserStatus.expired,
        UserStatus.disabled,
    ):
        try:
            async with AsyncSessionLocal() as db:
                result = await db.execute(
                    select(User)
                    .where(User.id == int(user_id))
                    .options(
                        selectinload(User.panel_accounts).selectinload(
                            PanelAccount.panel
                        ),
                        selectinload(User.groups),
                    )
                )
                user = result.scalar_one_or_none()
                if user is not None:
                    await sync_modify_user(
                        db,
                        user,
                        skip_nginx_sync=True,
                        freeze_fast=True,
                        remote_timeout=8,
                    )
                    await db.commit()
        except Exception:  # noqa: BLE001
            logger.warning(
                "heal pool-safe freeze user_id=%s failed", user_id, exc_info=True
            )

    logger.info(
        "healed coverage pool-safe user_id=%s gaps=%s queued=%s",
        user_id,
        gap_n,
        len(account_ids),
    )
    return gap_n


async def heal_recent_empty_users(
    *,
    limit_users: int = 30,
    max_age_hours: float = 48.0,
) -> int:
    """Hard-heal users that still have groups but zero active remotes.

    This is the safety net for bulk/create background tasks that died after
    the HTTP response — without it, cards can stick at ۰/۰ forever when
    AUTO_RETRY_ERRORS is off and no pending rows existed yet.
    """
    from sqlalchemy import text

    from app.core.database import AsyncSessionLocal, background_db_sem
    from app.api.subscription import invalidate_user_feed_cache

    n = 0
    try:
        hours = max(1.0, float(max_age_hours))
        lim = max(1, int(limit_users))
        async with AsyncSessionLocal() as db:
            rows = await db.execute(
                text(
                    """
                    SELECT u.id
                    FROM users u
                    WHERE u.status IN ('active', 'on_hold', 'limited', 'expired')
                      AND u.created_at > now() - (interval '1 hour' * :hrs)
                      AND EXISTS (
                        SELECT 1 FROM user_groups ug WHERE ug.user_id = u.id
                      )
                      AND NOT EXISTS (
                        SELECT 1 FROM panel_accounts pa
                        WHERE pa.user_id = u.id
                          AND pa.status = 'active'
                      )
                    ORDER BY u.id DESC
                    LIMIT :lim
                    """
                ),
                {"hrs": float(hours), "lim": lim},
            )
            empty_ids = [int(r[0]) for r in rows.all() if r[0]]
            await db.rollback()
        if not empty_ids:
            return 0

        sem = background_db_sem()
        for uid in empty_ids:
            async with sem:
                try:
                    async with AsyncSessionLocal() as db:
                        result = await db.execute(
                            select(User)
                            .where(User.id == int(uid))
                            .options(
                                selectinload(User.groups),
                                selectinload(User.panel_accounts).selectinload(
                                    PanelAccount.panel
                                ),
                            )
                        )
                        user = result.scalar_one_or_none()
                        if user is None:
                            continue
                        gids = [
                            int(g.id)
                            for g in (user.groups or [])
                            if getattr(g, "id", None)
                        ]
                        if not gids:
                            ug = await db.execute(
                                select(UserGroup.group_id).where(
                                    UserGroup.user_id == int(uid)
                                )
                            )
                            gids = [
                                int(r[0]) for r in ug.all() if r[0] is not None
                            ]
                        targets = (
                            await resolve_panels_for_groups(db, gids)
                            if gids
                            else []
                        )
                        if not targets:
                            continue
                        await ensure_pending_panel_accounts(db, [user], targets)
                        await db.commit()
                        await provision_user_on_panels(
                            db,
                            user,
                            targets,
                            fast=True,
                            overall_timeout=min(
                                120.0, max(40.0, 8.0 + 2.5 * len(targets))
                            ),
                            skip_astra_rebuild=True,
                        )
                        await db.commit()
                    await hydrate_share_links_pool_safe(int(uid))
                    try:
                        invalidate_user_feed_cache(int(uid))
                    except Exception:  # noqa: BLE001
                        pass
                    n += 1
                except Exception:  # noqa: BLE001
                    logger.exception(
                        "heal_recent_empty_users failed user_id=%s", uid
                    )
        if n:
            logger.info("heal_recent_empty_users healed=%s", n)
    except Exception:  # noqa: BLE001
        logger.exception("heal_recent_empty_users failed")
    return n


async def drain_pending_panel_accounts(
    *,
    limit_accounts: int = 400,
    prefer_partial_users: bool = True,
) -> dict[str, int]:
    """Fire creates for pending/error rows — empties first, then partials.

    Critical: prior «prefer_partial» filled the whole limit with users who
    already had ≥1 active, so ۰/۹ cards (all pending/error) starved forever.
    Empties now take the first half of the wave; partials fill the rest.
    """
    from sqlalchemy import text

    from app.core.database import AsyncSessionLocal

    lim = max(20, min(2000, int(limit_accounts)))
    ids: list[int] = []
    try:
        async with AsyncSessionLocal() as db:
            # Only live sale users — limited/expired stay freeze-only.
            # Skip intentional ASTRA_QUOTA_FROZEN marks (not create failures).
            # Alternate ASC/DESC each minute so one sticky panel id range
            # cannot starve the rest of the backlog forever.
            order_sql = (
                "pa.id ASC" if (int(time.time()) // 60) % 2 else "pa.id DESC"
            )
            have: set[int] = set()
            empty_lim = max(10, lim // 2) if prefer_partial_users else lim
            # Pass A0: brand-new sales (last 2h) — never wait behind 50k backlog.
            rows = await db.execute(
                text(
                    f"""
                    SELECT pa.id
                    FROM panel_accounts pa
                    JOIN users u ON u.id = pa.user_id
                    JOIN panels p ON p.id = pa.panel_id
                    WHERE pa.status IN ('pending', 'error')
                      AND u.status IN ('active', 'on_hold')
                      AND p.is_active IS TRUE
                      AND coalesce(pa.error_message, '') NOT LIKE 'ASTRA_QUOTA_FROZEN%'
                      AND coalesce(pa.error_message, '') NOT ILIKE '%user not found%'
                      AND coalesce(pa.error_message, '') NOT ILIKE '%پیدا نشد%'
                      AND u.created_at IS NOT NULL
                      AND u.created_at > NOW() - INTERVAL '2 hours'
                    ORDER BY u.created_at DESC, {order_sql}
                    LIMIT :lim
                    """
                ),
                {"lim": max(20, lim // 2)},
            )
            for r in rows.all():
                if not r[0]:
                    continue
                aid = int(r[0])
                if aid in have:
                    continue
                ids.append(aid)
                have.add(aid)
            # Pass A: users with ZERO active remotes (۰/N cards) — never starve.
            rows = await db.execute(
                text(
                    f"""
                    SELECT pa.id
                    FROM panel_accounts pa
                    JOIN users u ON u.id = pa.user_id
                    JOIN panels p ON p.id = pa.panel_id
                    WHERE pa.status IN ('pending', 'error')
                      AND u.status IN ('active', 'on_hold')
                      AND p.is_active IS TRUE
                      AND coalesce(pa.error_message, '') NOT LIKE 'ASTRA_QUOTA_FROZEN%'
                      AND coalesce(pa.error_message, '') NOT ILIKE '%user not found%'
                      AND coalesce(pa.error_message, '') NOT ILIKE '%پیدا نشد%'
                      AND NOT EXISTS (
                        SELECT 1 FROM panel_accounts a2
                        WHERE a2.user_id = pa.user_id
                          AND a2.status = 'active'
                      )
                    ORDER BY {order_sql}
                    LIMIT :lim
                    """
                ),
                {"lim": empty_lim},
            )
            for r in rows.all():
                if not r[0]:
                    continue
                aid = int(r[0])
                if aid in have:
                    continue
                ids.append(aid)
                have.add(aid)
            if prefer_partial_users and len(ids) < lim:
                # Pass B: partial users (already have some active).
                rows = await db.execute(
                    text(
                        f"""
                        SELECT pa.id
                        FROM panel_accounts pa
                        JOIN users u ON u.id = pa.user_id
                        JOIN panels p ON p.id = pa.panel_id
                        WHERE pa.status IN ('pending', 'error')
                          AND u.status IN ('active', 'on_hold')
                          AND p.is_active IS TRUE
                          AND coalesce(pa.error_message, '') NOT LIKE 'ASTRA_QUOTA_FROZEN%'
                          AND coalesce(pa.error_message, '') NOT ILIKE '%user not found%'
                          AND coalesce(pa.error_message, '') NOT ILIKE '%پیدا نشد%'
                          AND EXISTS (
                            SELECT 1 FROM panel_accounts a2
                            WHERE a2.user_id = pa.user_id
                              AND a2.status = 'active'
                          )
                        ORDER BY {order_sql}
                        LIMIT :lim
                        """
                    ),
                    {"lim": lim},
                )
                for r in rows.all():
                    if not r[0]:
                        continue
                    aid = int(r[0])
                    if aid in have:
                        continue
                    ids.append(aid)
                    have.add(aid)
                    if len(ids) >= lim:
                        break
            if len(ids) < lim:
                # Pass C: leftover sticky errors of any live user.
                rows = await db.execute(
                    text(
                        f"""
                        SELECT pa.id
                        FROM panel_accounts pa
                        JOIN users u ON u.id = pa.user_id
                        JOIN panels p ON p.id = pa.panel_id
                        WHERE pa.status IN ('pending', 'error')
                          AND u.status IN ('active', 'on_hold')
                          AND p.is_active IS TRUE
                          AND coalesce(pa.error_message, '') NOT LIKE 'ASTRA_QUOTA_FROZEN%'
                          AND coalesce(pa.error_message, '') NOT ILIKE '%user not found%'
                          AND coalesce(pa.error_message, '') NOT ILIKE '%پیدا نشد%'
                        ORDER BY {order_sql}
                        LIMIT :lim
                        """
                    ),
                    {"lim": lim + len(have)},
                )
                for r in rows.all():
                    if not r[0]:
                        continue
                    aid = int(r[0])
                    if aid in have:
                        continue
                    ids.append(aid)
                    have.add(aid)
                    if len(ids) >= lim:
                        break
            await db.rollback()
    except Exception:  # noqa: BLE001
        logger.exception("drain_pending_panel_accounts select failed")
        return {"queued": 0, "ok_now": 0}

    if not ids:
        return {"queued": 0, "ok_now": 0}

    tasks = start_account_provisions(ids)
    # Wait longer so empties actually land before the next loop tick.
    done, _pending = await asyncio.wait(tasks, timeout=18.0)
    ok_now = 0
    for t in done:
        try:
            if t.result():
                ok_now += 1
        except Exception:  # noqa: BLE001
            pass
    logger.info(
        "drain_pending_panel_accounts queued=%s done_now=%s ok_now=%s",
        len(ids),
        len(done),
        ok_now,
    )
    return {"queued": len(ids), "ok_now": ok_now}


async def find_incomplete_coverage_user_ids(*, limit: int = 200) -> list[int]:
    """Users whose groups need more distinct active panels than they have rows.

    Critical: prior heal SQL only found sticky pending/error among *existing*
    rows. Users stuck at ۲۱/۳۲ with no missing-row pending never got selected,
    so coverage heal looked idle while thousands of slots stayed empty forever.
    """
    from sqlalchemy import text

    from app.core.database import AsyncSessionLocal

    lim = max(1, min(5000, int(limit)))
    async with AsyncSessionLocal() as db:
        rows = await db.execute(
            text(
                """
                SELECT u.id
                FROM users u
                WHERE u.status IN ('active', 'on_hold')
                  AND (
                    SELECT count(DISTINCT gp.panel_id)
                    FROM user_groups ug
                    JOIN group_panels gp ON gp.group_id = ug.group_id
                    JOIN panels p ON p.id = gp.panel_id AND p.is_active IS TRUE
                    WHERE ug.user_id = u.id
                  ) > (
                    SELECT count(DISTINCT pa.panel_id)
                    FROM panel_accounts pa
                    JOIN panels p2 ON p2.id = pa.panel_id AND p2.is_active IS TRUE
                    WHERE pa.user_id = u.id
                      AND pa.status IN ('active', 'error', 'pending')
                  )
                ORDER BY (
                  (
                    SELECT count(DISTINCT gp.panel_id)
                    FROM user_groups ug
                    JOIN group_panels gp ON gp.group_id = ug.group_id
                    JOIN panels p ON p.id = gp.panel_id AND p.is_active IS TRUE
                    WHERE ug.user_id = u.id
                  ) - (
                    SELECT count(DISTINCT pa.panel_id)
                    FROM panel_accounts pa
                    JOIN panels p2 ON p2.id = pa.panel_id AND p2.is_active IS TRUE
                    WHERE pa.user_id = u.id
                      AND pa.status IN ('active', 'error', 'pending')
                  )
                ) DESC,
                u.id DESC
                LIMIT :lim
                """
            ),
            {"lim": lim},
        )
        ids = [int(r[0]) for r in rows.all() if r[0]]
        await db.rollback()
    return ids


async def seed_missing_coverage_pendings(*, limit_slots: int = 4000) -> int:
    """Insert/revive pending PanelAccount rows for missing group×panel slots.

    Without this, drain_pending has nothing to chew — missing panels never
    appear as pending, so workers never create them. Deleted twins must be
    revived (unique uq_user_panel_group) instead of inserted again.
    """
    from sqlalchemy import text

    from app.core.database import AsyncSessionLocal

    lim = max(50, min(20000, int(limit_slots)))
    revived = 0
    inserted = 0
    async with AsyncSessionLocal() as db:
        # 1) Revive deleted rows that still match needed group×panel slots.
        rev = await db.execute(
            text(
                """
                UPDATE panel_accounts pa
                SET status = 'pending',
                    links = '[]'::json,
                    links_by_group = '{}'::json,
                    error_message = NULL,
                    remote_username = NULL,
                    remote_id = NULL,
                    uuid = NULL
                WHERE pa.id IN (
                  SELECT pa2.id
                  FROM panel_accounts pa2
                  JOIN users u ON u.id = pa2.user_id
                    AND u.status IN ('active', 'on_hold')
                  JOIN panels p ON p.id = pa2.panel_id AND p.is_active IS TRUE
                  WHERE pa2.status = 'deleted'
                    AND EXISTS (
                      SELECT 1 FROM user_groups ug
                      JOIN group_panels gp ON gp.group_id = ug.group_id
                      WHERE ug.user_id = pa2.user_id
                        AND gp.panel_id = pa2.panel_id
                        AND coalesce(gp.group_id, 0) = coalesce(pa2.group_id, 0)
                    )
                  ORDER BY pa2.id DESC
                  LIMIT :lim
                )
                RETURNING pa.id
                """
            ),
            {"lim": lim},
        )
        revived = len([r for r in rev.all() if r[0]])

        # 2) Insert only when no row exists at all for that unique key.
        result = await db.execute(
            text(
                """
                INSERT INTO panel_accounts (
                  user_id, panel_id, group_id, status,
                  links, links_by_group,
                  used_traffic, coeff_anchor_raw, coeff_anchor_weighted
                )
                SELECT
                  ug.user_id,
                  gp.panel_id,
                  gp.group_id,
                  'pending',
                  '[]'::json,
                  '{}'::json,
                  0,
                  0,
                  0
                FROM user_groups ug
                JOIN users u ON u.id = ug.user_id
                  AND u.status IN ('active', 'on_hold')
                JOIN group_panels gp ON gp.group_id = ug.group_id
                JOIN panels p ON p.id = gp.panel_id AND p.is_active IS TRUE
                WHERE NOT EXISTS (
                  SELECT 1 FROM panel_accounts pa
                  WHERE pa.user_id = ug.user_id
                    AND pa.panel_id = gp.panel_id
                    AND coalesce(pa.group_id, 0) = coalesce(gp.group_id, 0)
                )
                ORDER BY ug.user_id DESC, gp.panel_id
                LIMIT :lim
                RETURNING id
                """
            ),
            {"lim": lim},
        )
        inserted = len([r for r in result.all() if r[0]])
        await db.commit()
    total = revived + inserted
    if total:
        logger.warning(
            "seed_missing_coverage_pendings revived=%s inserted=%s",
            revived,
            inserted,
        )
    return total


async def heal_users_missing_panel_accounts(*, limit_users: int = 20) -> int:
    """Heal users with zero OR partial panel coverage (missing group×panel slots).

    One short DB session per user — never holds a connection across HTTP.
    Never deletes accounts/users; only provisions missing slots + hydrates links.
    """
    from sqlalchemy import text

    from app.core.database import AsyncSessionLocal, background_db_sem

    # Prefer the hard empty-remote safety net first (۰/۰ cards).
    n = 0
    try:
        n += await heal_recent_empty_users(
            limit_users=max(5, min(40, int(limit_users))),
            max_age_hours=168.0,
        )
    except Exception:  # noqa: BLE001
        logger.debug("heal_recent_empty_users via coverage skipped", exc_info=True)

    # Seed missing slots as pending so workers/drain can create remotes.
    try:
        # Cap seed waves — huge inserts + parallel creates stampeded QueuePool
        # and delayed freeze/kill for exhausted users.
        seeded = await seed_missing_coverage_pendings(
            limit_slots=max(200, min(1500, int(limit_users) * 20))
        )
        if seeded:
            n += 1
    except Exception:  # noqa: BLE001
        logger.warning("seed_missing_coverage_pendings failed", exc_info=True)

    # Fast path: drain sticky pending/error slots fleet-wide (partial first).
    try:
        drained = await drain_pending_panel_accounts(
            limit_accounts=max(80, min(200, int(limit_users) * 12)),
            prefer_partial_users=True,
        )
        if int(drained.get("queued") or 0) > 0:
            n += 1
    except Exception:  # noqa: BLE001
        logger.debug("drain_pending via coverage skipped", exc_info=True)

    try:
        # True incomplete (missing panel rows), worst gaps first.
        candidate_ids = await find_incomplete_coverage_user_ids(
            limit=max(80, int(limit_users) * 8)
        )
        # Also sticky pending/error among existing rows (old path).
        async with AsyncSessionLocal() as db:
            rows = await db.execute(
                text(
                    """
                    SELECT u.id
                    FROM users u
                    JOIN panel_accounts pa ON pa.user_id = u.id
                    WHERE u.status IN ('active', 'on_hold')
                      AND pa.status <> 'deleted'
                    GROUP BY u.id
                    HAVING count(*) FILTER (WHERE pa.status = 'active') < count(*)
                    ORDER BY
                      (count(*) FILTER (WHERE pa.status = 'active') > 0) DESC,
                      u.id DESC
                    LIMIT :lim
                    """
                ),
                {"lim": max(40, int(limit_users) * 4)},
            )
            for r in rows.all():
                if r[0] and int(r[0]) not in candidate_ids:
                    candidate_ids.append(int(r[0]))
            await db.rollback()

        sem = background_db_sem()
        cap = max(8, int(limit_users) * 3)
        for uid in candidate_ids:
            if n >= cap:
                break
            async with sem:
                try:
                    needs_heal = False
                    needs_hydrate = False
                    async with AsyncSessionLocal() as db:
                        result = await db.execute(
                            select(User)
                            .where(User.id == int(uid))
                            .options(
                                selectinload(User.groups),
                                selectinload(User.panel_accounts).selectinload(
                                    PanelAccount.panel
                                ),
                            )
                        )
                        user = result.scalar_one_or_none()
                        if user is None:
                            continue
                        gaps = await user_coverage_gaps(
                            db, user, include_empty_links=True
                        )
                        if gaps:
                            needs_heal = True
                        else:
                            from app.adapters.http_utils import (
                                is_share_link as _isl,
                                is_subscription_ref as _isr,
                            )

                            empty = [
                                a
                                for a in (user.panel_accounts or [])
                                if a.status
                                in (
                                    PanelAccountStatus.active,
                                    PanelAccountStatus.error,
                                    PanelAccountStatus.pending,
                                )
                                and not any(
                                    _isl(str(x)) for x in (a.links or []) if x
                                )
                                and any(
                                    _isr(str(x)) for x in (a.links or []) if x
                                )
                            ]
                            needs_hydrate = bool(empty)
                    if needs_heal:
                        # Empties need a real create wave, not a 22s peek.
                        healed = await heal_user_coverage_pool_safe(
                            int(uid), wait=45.0, include_empty_links=True
                        )
                        if healed:
                            n += 1
                            try:
                                from app.api.subscription import (
                                    invalidate_user_feed_cache,
                                )

                                invalidate_user_feed_cache(int(uid))
                            except Exception:  # noqa: BLE001
                                pass
                    elif needs_hydrate:
                        got = await asyncio.wait_for(
                            hydrate_share_links_pool_safe(int(uid)), timeout=22.0
                        )
                        if got:
                            n += 1
                            try:
                                from app.api.subscription import (
                                    invalidate_user_feed_cache,
                                )

                                invalidate_user_feed_cache(int(uid))
                            except Exception:  # noqa: BLE001
                                pass
                except Exception:  # noqa: BLE001
                    logger.debug(
                        "heal missing coverage user_id=%s skipped",
                        uid,
                        exc_info=True,
                    )
    except Exception:  # noqa: BLE001
        logger.exception("heal missing panel accounts failed")
    return n


_NO_SHARE_SQL = """
(
  pa.links IS NULL
  OR trim(coalesce(pa.links::text, '')) IN ('', '[]', 'null', 'Null')
  OR (
    pa.links::text NOT ILIKE '%vless://%'
    AND pa.links::text NOT ILIKE '%vmess://%'
    AND pa.links::text NOT ILIKE '%trojan://%'
    AND pa.links::text NOT ILIKE '%ss://%'
    AND pa.links::text NOT ILIKE '%shadowsocks://%'
    AND pa.links::text NOT ILIKE '%hysteria%'
    AND pa.links::text NOT ILIKE '%hy2://%'
    AND pa.links::text NOT ILIKE '%tuic://%'
    AND pa.links::text NOT ILIKE '%wireguard://%'
  )
)
"""


async def restamp_empty_share_actives(*, limit_accounts: int = 800) -> int:
    """Demote active rows with only /sub or empty links → pending for drain/heal.

    Status=active with no real share link looks «healthy» in old UI counts and
    was skipped by drain_pending (pending/error only) — classic ۱۷/۲۱ cards.
    """
    from sqlalchemy import text

    from app.core.database import AsyncSessionLocal

    lim = max(20, min(5000, int(limit_accounts)))
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            text(
                f"""
                UPDATE panel_accounts pa
                SET status = 'pending',
                    error_message = NULL
                WHERE pa.id IN (
                  SELECT pa2.id
                  FROM panel_accounts pa2
                  JOIN users u ON u.id = pa2.user_id
                  JOIN panels p ON p.id = pa2.panel_id
                  WHERE pa2.status = 'active'
                    AND u.status IN ('active', 'on_hold')
                    AND p.is_active IS TRUE
                    AND {_NO_SHARE_SQL.replace('pa.', 'pa2.')}
                  ORDER BY pa2.id DESC
                  LIMIT :lim
                )
                RETURNING pa.id
                """
            ),
            {"lim": lim},
        )
        n = len([r for r in result.all() if r[0]])
        await db.commit()
    if n:
        logger.warning("restamp_empty_share_actives n=%s", n)
    return n


async def find_zero_active_user_ids(*, limit: int = 200) -> list[int]:
    """Active sale users with groups but zero usable (share-linked) remotes."""
    from sqlalchemy import text

    from app.core.database import AsyncSessionLocal

    lim = max(1, min(2000, int(limit)))
    async with AsyncSessionLocal() as db:
        rows = await db.execute(
            text(
                f"""
                SELECT u.id
                FROM users u
                WHERE u.status IN ('active', 'on_hold')
                  AND EXISTS (
                    SELECT 1 FROM user_groups ug WHERE ug.user_id = u.id
                  )
                  AND NOT EXISTS (
                    SELECT 1 FROM panel_accounts pa
                    JOIN panels p ON p.id = pa.panel_id AND p.is_active IS TRUE
                    WHERE pa.user_id = u.id
                      AND pa.status = 'active'
                      AND NOT {_NO_SHARE_SQL}
                  )
                  AND EXISTS (
                    SELECT 1 FROM panel_accounts pa2
                    JOIN panels p2 ON p2.id = pa2.panel_id AND p2.is_active IS TRUE
                    WHERE pa2.user_id = u.id
                      AND pa2.status IN ('pending', 'error', 'active')
                  )
                ORDER BY u.id DESC
                LIMIT :lim
                """
            ),
            {"lim": lim},
        )
        ids = [int(r[0]) for r in rows.all() if r[0]]
        await db.rollback()
    return ids


async def find_partial_share_user_ids(*, limit: int = 200) -> list[int]:
    """Users with some share links but still pending/error/empty-share slots."""
    from sqlalchemy import text

    from app.core.database import AsyncSessionLocal

    lim = max(1, min(2000, int(limit)))
    async with AsyncSessionLocal() as db:
        rows = await db.execute(
            text(
                f"""
                SELECT u.id
                FROM users u
                WHERE u.status IN ('active', 'on_hold')
                  AND EXISTS (
                    SELECT 1 FROM panel_accounts pa
                    JOIN panels p ON p.id = pa.panel_id AND p.is_active IS TRUE
                    WHERE pa.user_id = u.id
                      AND pa.status = 'active'
                      AND NOT {_NO_SHARE_SQL}
                  )
                  AND EXISTS (
                    SELECT 1 FROM panel_accounts pa2
                    JOIN panels p2 ON p2.id = pa2.panel_id AND p2.is_active IS TRUE
                    WHERE pa2.user_id = u.id
                      AND pa2.status <> 'deleted'
                      AND (
                        pa2.status IN ('pending', 'error')
                        OR (pa2.status = 'active' AND {_NO_SHARE_SQL.replace('pa.', 'pa2.')})
                      )
                      AND coalesce(pa2.error_message, '') NOT LIKE 'ASTRA_QUOTA_FROZEN%'
                  )
                ORDER BY u.id DESC
                LIMIT :lim
                """
            ),
            {"lim": lim},
        )
        ids = [int(r[0]) for r in rows.all() if r[0]]
        await db.rollback()
    return ids


async def _user_panel_chip(uid: int) -> tuple[int, int, int]:
    """Return (ok_share_panels, total_panels, pending_or_error)."""
    from app.adapters.http_utils import is_share_link
    from app.core.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        rows = (
            await db.execute(
                select(PanelAccount)
                .where(
                    PanelAccount.user_id == int(uid),
                    PanelAccount.status != PanelAccountStatus.deleted,
                )
                .options(selectinload(PanelAccount.panel))
            )
        ).scalars().all()
        ok: set[int] = set()
        allp: set[int] = set()
        bad = 0
        for a in rows:
            panel = a.panel
            if panel is not None and not bool(getattr(panel, "is_active", True)):
                if a.status != PanelAccountStatus.active:
                    continue
            pid = int(a.panel_id)
            allp.add(pid)
            shares = [
                x for x in (a.links or []) if x and is_share_link(str(x))
            ]
            if shares:
                ok.add(pid)
            elif a.status in (
                PanelAccountStatus.pending,
                PanelAccountStatus.error,
                PanelAccountStatus.active,
            ):
                bad += 1
        await db.rollback()
    return len(ok), len(allp), bad


async def complete_user_panel_coverage(
    user_id: int,
    *,
    group_ids: list[int] | None = None,
    max_rounds: int = 5,
    round_budget: float = 70.0,
) -> dict:
    """Force every selected panel to a real share link — used right after create.

    When panels are up, one sale must not stick at ۵/۹. Clears circuits, runs
    parallel ``provision_user_on_panels``, then waits on leftover account tasks
    for several rounds until chip is N/N or rounds exhaust.
    """
    from app.api.subscription import invalidate_user_feed_cache
    from app.core.database import AsyncSessionLocal
    from app.core.panel_circuit import clear_panel_circuit

    uid = int(user_id)
    gids = [int(x) for x in (group_ids or []) if x]
    rounds = 0
    before = await _user_panel_chip(uid)

    for rounds in range(1, max(1, int(max_rounds)) + 1):
        ok, total, bad = await _user_panel_chip(uid)
        if total > 0 and ok >= total and bad == 0:
            break
        panels: list = []
        pending_ids: list[int] = []
        async with AsyncSessionLocal() as db:
            user = (
                await db.execute(
                    select(User)
                    .where(User.id == uid)
                    .options(
                        selectinload(User.groups),
                        selectinload(User.panel_accounts).selectinload(
                            PanelAccount.panel
                        ),
                    )
                )
            ).scalar_one_or_none()
            if user is None:
                return {
                    "user_id": uid,
                    "ok": 0,
                    "total": 0,
                    "rounds": rounds,
                    "done": False,
                }
            if not gids:
                gids = [
                    int(g.id)
                    for g in (user.groups or [])
                    if getattr(g, "id", None)
                ]
                if not gids:
                    ug = await db.execute(
                        select(UserGroup.group_id).where(
                            UserGroup.user_id == uid
                        )
                    )
                    gids = [int(r[0]) for r in ug.all() if r[0]]
            raw = await resolve_panels_for_groups(db, gids) if gids else []
            panels = [
                (_touch_panel_for_detach(p, db), dict(cfg or {}), int(gid or 0))
                for p, cfg, gid in (raw or [])
            ]
            await ensure_pending_panel_accounts(db, [user], panels)
            await db.commit()
            # Clear circuits on this user's sticky panels so creates actually run.
            for a in user.panel_accounts or []:
                if a.status in (
                    PanelAccountStatus.pending,
                    PanelAccountStatus.error,
                ):
                    try:
                        clear_panel_circuit(int(a.panel_id))
                    except Exception:  # noqa: BLE001
                        pass
            rows = await db.execute(
                select(PanelAccount.id, PanelAccount.panel_id).where(
                    PanelAccount.user_id == uid,
                    PanelAccount.status.in_(
                        (
                            PanelAccountStatus.pending,
                            PanelAccountStatus.error,
                        )
                    ),
                )
            )
            for aid, pid in rows.all():
                if aid:
                    pending_ids.append(int(aid))
                if pid:
                    try:
                        clear_panel_circuit(int(pid))
                    except Exception:  # noqa: BLE001
                        pass
            await db.rollback()

        if panels:
            async with AsyncSessionLocal() as sdb:
                user2 = (
                    await sdb.execute(select(User).where(User.id == uid))
                ).scalar_one_or_none()
                if user2 is not None:
                    n_jobs = max(1, len(panels))
                    # Budget must cover Sanaei hot-boxes (~42s) across waves.
                    budget = min(
                        320.0,
                        max(
                            float(round_budget),
                            42.0 * ((n_jobs + 23) // 24) + 35.0,
                        ),
                    )
                    try:
                        await provision_user_on_panels(
                            sdb,
                            user2,
                            panels,
                            fast=True,
                            gaps_only=True,
                            overall_timeout=budget,
                        )
                    except Exception:  # noqa: BLE001
                        logger.exception(
                            "complete coverage provision user_id=%s round=%s",
                            uid,
                            rounds,
                        )

        try:
            await hydrate_share_links_pool_safe(uid)
        except Exception:  # noqa: BLE001
            pass

        # Re-read leftovers and WAIT on them (not fire-and-forget).
        async with AsyncSessionLocal() as db:
            rows = await db.execute(
                select(PanelAccount.id).where(
                    PanelAccount.user_id == uid,
                    PanelAccount.status.in_(
                        (
                            PanelAccountStatus.pending,
                            PanelAccountStatus.error,
                        )
                    ),
                )
            )
            pending_ids = [int(r[0]) for r in rows.all() if r[0]]
            await db.rollback()
        if pending_ids:
            tasks = start_account_provisions(pending_ids)
            if tasks:
                wait_s = min(
                    200.0,
                    max(35.0, 42.0 * ((len(tasks) + 19) // 20) + 20.0),
                )
                await asyncio.wait(tasks, timeout=wait_s)
            try:
                await hydrate_share_links_pool_safe(uid)
            except Exception:  # noqa: BLE001
                pass

        try:
            await heal_user_coverage_pool_safe(
                uid,
                wait=min(90.0, max(25.0, float(round_budget) * 0.6)),
                include_empty_links=True,
            )
        except Exception:  # noqa: BLE001
            pass

    after = await _user_panel_chip(uid)
    try:
        invalidate_user_feed_cache(uid)
    except Exception:  # noqa: BLE001
        pass
    done = after[1] > 0 and after[0] >= after[1]
    logger.info(
        "complete coverage user_id=%s %s/%s -> %s/%s rounds=%s done=%s",
        uid,
        before[0],
        before[1],
        after[0],
        after[1],
        rounds,
        done,
    )
    return {
        "user_id": uid,
        "before": f"{before[0]}/{before[1]}",
        "after": f"{after[0]}/{after[1]}",
        "ok": after[0],
        "total": after[1],
        "pending_left": after[2],
        "rounds": rounds,
        "done": done,
    }


async def find_recent_incomplete_user_ids(
    *,
    limit: int = 30,
    max_age_minutes: float = 90.0,
) -> list[int]:
    """Sale users created recently that still have pending/error or empty share."""
    from sqlalchemy import text

    from app.core.database import AsyncSessionLocal

    lim = max(1, min(200, int(limit)))
    mins = max(5.0, min(24 * 60.0, float(max_age_minutes)))
    async with AsyncSessionLocal() as db:
        rows = await db.execute(
            text(
                f"""
                SELECT u.id
                FROM users u
                WHERE u.status IN ('active', 'on_hold')
                  AND u.created_at IS NOT NULL
                  AND u.created_at > NOW() - (:mins * INTERVAL '1 minute')
                  AND EXISTS (
                    SELECT 1 FROM panel_accounts pa
                    JOIN panels p ON p.id = pa.panel_id AND p.is_active IS TRUE
                    WHERE pa.user_id = u.id
                      AND pa.status <> 'deleted'
                      AND (
                        pa.status IN ('pending', 'error')
                        OR (pa.status = 'active' AND {_NO_SHARE_SQL})
                      )
                      AND coalesce(pa.error_message, '') NOT LIKE 'ASTRA_QUOTA_FROZEN%'
                  )
                ORDER BY u.created_at DESC
                LIMIT :lim
                """
            ),
            {"lim": lim, "mins": mins},
        )
        ids = [int(r[0]) for r in rows.all() if r[0]]
        await db.rollback()
    return ids


async def repair_incomplete_panel_coverage(
    *,
    usernames: list[str] | None = None,
    limit_users: int = 40,
    wait_per_user: float = 75.0,
) -> dict:
    """Inspect + force-complete missing/pending panel slots (bypasses 50k drain queue).

    Used by ops script and can be called for named sticky chips like ۵/۹.
    Uses ``provision_user_on_panels(fast=True)`` which does not circuit-skip
    brand-new creates the way drain alone does.
    """
    from app.api.subscription import invalidate_user_feed_cache
    from app.core.database import AsyncSessionLocal

    report: dict = {"users": [], "repaired": 0, "still_partial": 0}
    ids: list[int] = []
    names = [str(x).strip() for x in (usernames or []) if str(x).strip()]
    if names:
        async with AsyncSessionLocal() as db:
            rows = await db.execute(
                select(User.id, User.username).where(User.username.in_(names))
            )
            found = {str(r[1]): int(r[0]) for r in rows.all() if r[0]}
            await db.rollback()
        for n in names:
            if n in found:
                ids.append(found[n])
            else:
                report["users"].append(
                    {"username": n, "ok": False, "detail": "not_found"}
                )
    else:
        # Prefer partial share chips, then missing-row incompletes.
        for uid in await find_partial_share_user_ids(
            limit=max(5, int(limit_users))
        ):
            if uid not in ids:
                ids.append(int(uid))
        for uid in await find_incomplete_coverage_user_ids(
            limit=max(5, int(limit_users))
        ):
            if uid not in ids:
                ids.append(int(uid))
        ids = ids[: max(1, int(limit_users))]

    try:
        await restamp_empty_share_actives(
            limit_accounts=max(80, min(400, len(ids) * 20 or 80))
        )
    except Exception:  # noqa: BLE001
        logger.debug("repair restamp failed", exc_info=True)

    # Clear circuits on panels that still have sticky pending for these users —
    # otherwise drain/_provision_account_now skips forever while UI shows ۵/۹.
    try:
        from app.core.panel_circuit import clear_panel_circuit

        async with AsyncSessionLocal() as db:
            rows = await db.execute(
                select(PanelAccount.panel_id)
                .where(
                    PanelAccount.user_id.in_(ids or [-1]),
                    PanelAccount.status.in_(
                        (
                            PanelAccountStatus.pending,
                            PanelAccountStatus.error,
                        )
                    ),
                )
                .distinct()
            )
            pids = [int(r[0]) for r in rows.all() if r[0]]
            await db.rollback()
        for pid in pids:
            clear_panel_circuit(pid)
    except Exception:  # noqa: BLE001
        logger.debug("repair clear circuits failed", exc_info=True)

    for uid in ids:
        before = await _user_panel_chip(uid)
        uname = ""
        try:
            panels: list = []
            async with AsyncSessionLocal() as db:
                user = (
                    await db.execute(
                        select(User)
                        .where(User.id == int(uid))
                        .options(
                            selectinload(User.panel_accounts).selectinload(
                                PanelAccount.panel
                            ),
                            selectinload(User.groups),
                        )
                    )
                ).scalar_one_or_none()
                if user is None:
                    continue
                uname = str(user.username)
                gids = [
                    int(g.id)
                    for g in (user.groups or [])
                    if getattr(g, "id", None)
                ]
                if not gids:
                    ug = await db.execute(
                        select(UserGroup.group_id).where(
                            UserGroup.user_id == int(uid)
                        )
                    )
                    gids = [int(r[0]) for r in ug.all() if r[0]]
                raw_panels = await resolve_panels_for_groups(db, gids)
                panels = [
                    (_touch_panel_for_detach(p, db), dict(cfg or {}), int(gid or 0))
                    for p, cfg, gid in (raw_panels or [])
                ]
                await db.rollback()
            if panels:
                async with AsyncSessionLocal() as sdb:
                    user2 = (
                        await sdb.execute(
                            select(User).where(User.id == int(uid))
                        )
                    ).scalar_one_or_none()
                    if user2 is not None:
                        n_jobs = max(1, len(panels))
                        await provision_user_on_panels(
                            sdb,
                            user2,
                            panels,
                            fast=True,
                            overall_timeout=min(
                                240.0,
                                max(
                                    float(wait_per_user),
                                    28.0 * n_jobs / 24.0 + 40.0,
                                ),
                            ),
                        )
        except Exception:  # noqa: BLE001
            logger.exception("repair provision user=%s failed", uid)

        try:
            async with AsyncSessionLocal() as db:
                user = (
                    await db.execute(
                        select(User)
                        .where(User.id == int(uid))
                        .options(
                            selectinload(User.panel_accounts).selectinload(
                                PanelAccount.panel
                            ),
                            selectinload(User.groups),
                        )
                    )
                ).scalar_one_or_none()
                if user is not None:
                    uname = str(user.username)
                    try:
                        await retry_failed_accounts(
                            db, user, overall_timeout=45.0
                        )
                        await db.commit()
                    except Exception:  # noqa: BLE001
                        try:
                            await db.rollback()
                        except Exception:  # noqa: BLE001
                            pass
        except Exception:  # noqa: BLE001
            logger.debug("repair retry user=%s failed", uid, exc_info=True)

        try:
            await heal_user_coverage_pool_safe(
                int(uid),
                wait=min(120.0, max(20.0, float(wait_per_user))),
                include_empty_links=True,
            )
        except Exception:  # noqa: BLE001
            logger.debug("repair heal user=%s failed", uid, exc_info=True)
        try:
            await hydrate_share_links_pool_safe(int(uid))
            await hydrate_share_links_pool_safe(int(uid))
        except Exception:  # noqa: BLE001
            pass
        try:
            pending_ids: list[int] = []
            async with AsyncSessionLocal() as db:
                rows = await db.execute(
                    select(PanelAccount.id).where(
                        PanelAccount.user_id == int(uid),
                        PanelAccount.status.in_(
                            (
                                PanelAccountStatus.pending,
                                PanelAccountStatus.error,
                            )
                        ),
                    )
                )
                pending_ids = [int(r[0]) for r in rows.all() if r[0]]
                await db.rollback()
            if pending_ids:
                start_account_provisions(pending_ids)
                # Brief wait so create wave starts before we re-chip.
                await asyncio.sleep(min(25.0, 1.5 * len(pending_ids) + 4.0))
                await hydrate_share_links_pool_safe(int(uid))
        except Exception:  # noqa: BLE001
            logger.debug("repair leftover user=%s failed", uid, exc_info=True)
        try:
            invalidate_user_feed_cache(int(uid))
        except Exception:  # noqa: BLE001
            pass
        after = await _user_panel_chip(uid)
        done = after[0] >= after[1] and after[1] > 0
        if done:
            report["repaired"] += 1
        else:
            report["still_partial"] += 1
        report["users"].append(
            {
                "username": uname or str(uid),
                "user_id": int(uid),
                "before": f"{before[0]}/{before[1]}",
                "after": f"{after[0]}/{after[1]}",
                "pending_left": after[2],
                "ok": done,
            }
        )
        logger.info(
            "repair coverage user=%s %s -> %s ok=%s",
            uname or uid,
            f"{before[0]}/{before[1]}",
            f"{after[0]}/{after[1]}",
            done,
        )
    return report


async def force_heal_zero_active_users(*, limit_users: int = 40) -> int:
    """Hard recreate wave for ۰/N (+ a few partials) — drain-first, short waits."""
    try:
        await restamp_empty_share_actives(
            limit_accounts=max(60, min(150, int(limit_users) * 10))
        )
    except Exception:  # noqa: BLE001
        logger.debug("restamp before force_heal failed", exc_info=True)
    # Fleet chew via drain — faster than 50s/user serial HTTP.
    try:
        await drain_pending_panel_accounts(
            limit_accounts=max(60, min(160, int(limit_users) * 10)),
            prefer_partial_users=True,
        )
    except Exception:  # noqa: BLE001
        logger.debug("drain before force_heal failed", exc_info=True)
    ids = await find_zero_active_user_ids(limit=max(5, int(limit_users)))
    try:
        # A few partials only — full partial fleet is handled by heal_users_missing.
        for uid in await find_partial_share_user_ids(
            limit=max(3, min(15, int(limit_users) // 2))
        ):
            if uid not in ids:
                ids.append(uid)
    except Exception:  # noqa: BLE001
        logger.debug("find_partial_share failed", exc_info=True)
    if not ids:
        return 0
    n = 0
    for uid in ids[: max(5, int(limit_users))]:
        try:
            healed = await heal_user_coverage_pool_safe(
                int(uid), wait=14.0, include_empty_links=True
            )
            if healed:
                n += 1
            try:
                await hydrate_share_links_pool_safe(int(uid))
            except Exception:  # noqa: BLE001
                pass
            try:
                from app.api.subscription import invalidate_user_feed_cache

                invalidate_user_feed_cache(int(uid))
            except Exception:  # noqa: BLE001
                pass
        except Exception:  # noqa: BLE001
            logger.debug("force_heal_zero_active user=%s failed", uid, exc_info=True)
    return n


async def ensure_pending_panel_accounts(
    db: AsyncSession,
    users: list[User],
    panels: list[tuple[Panel, dict] | tuple[Panel, dict, int]],
) -> int:
    """Create pending PanelAccount rows so the UI shows in-progress immediately."""
    targets = _normalize_panel_targets(panels)
    if not users or not targets:
        return 0
    user_ids = [int(u.id) for u in users]
    existing_rows = await db.execute(
        select(PanelAccount).where(PanelAccount.user_id.in_(user_ids))
    )
    have: dict[tuple[int, int, int], PanelAccount] = {}
    for a in existing_rows.scalars().all():
        have[
            (
                int(a.user_id),
                int(a.panel_id),
                int(getattr(a, "group_id", 0) or 0),
            )
        ] = a
    n = 0
    for user in users:
        uid = int(user.id)
        for panel, _cfg, group_id in targets:
            gid = int(group_id or 0)
            key = (uid, int(panel.id), gid)
            existing = have.get(key)
            if existing is not None:
                if existing.status == PanelAccountStatus.deleted:
                    existing.status = PanelAccountStatus.pending
                    existing.links = []
                    existing.links_by_group = {}
                    existing.error_message = None
                    n += 1
                continue
            acc = PanelAccount(
                user_id=uid,
                panel_id=panel.id,
                group_id=gid or None,
                status=PanelAccountStatus.pending,
            )
            db.add(acc)
            have[key] = acc
            n += 1
    if n:
        await db.flush()
    return n


def schedule_users_provision(
    user_ids: list[int],
    panel_specs: list[tuple[int, dict, int]],
) -> None:
    """Fire-and-forget remote create + hydrate so HTTP can return immediately."""
    ids = [int(x) for x in user_ids if x]
    if not ids or not panel_specs:
        return
    try:
        asyncio.create_task(
            _bg_users_provision(ids, panel_specs),
            name=f"astra-prov-{ids[0]}-n{len(ids)}",
        )
    except RuntimeError:
        pass


async def _bg_users_provision(
    user_ids: list[int],
    panel_specs: list[tuple[int, dict, int]],
) -> None:
    from app.core.database import AsyncSessionLocal
    from app.api.subscription import invalidate_user_feed_cache
    from app.services.ops_progress import finish_job_id, start_job

    n_users = len(user_ids)
    n_panels = len({int(pid) for pid, _, _ in panel_specs})
    job_id = start_job(
        "provision",
        f"اضافه کردن پنل به ساب ({n_users} کاربر · {n_panels} پنل)",
        total=n_users,
        message="در حال ساخت اکانت روی پنل‌ها و پر کردن لینک ساب…",
    )
    try:
        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(User)
                .where(User.id.in_(user_ids))
                .options(
                    selectinload(User.panel_accounts).selectinload(PanelAccount.panel)
                )
            )
            users = list(result.scalars().unique().all())
            pids = list({int(pid) for pid, _, _ in panel_specs})
            rows = await db.execute(
                select(Panel).where(Panel.id.in_(pids or [-1]))
            )
            by_id = {int(p.id): p for p in rows.scalars().all()}
            panels = [
                (by_id[pid], cfg, gid)
                for pid, cfg, gid in panel_specs
                if pid in by_id and bool(getattr(by_id[pid], "is_active", True))
            ]
            if users and panels:
                # One session for the batch wave is OK; cap concurrency so we
                # do not stampede remotes. Hydrate runs pool-safe AFTER close.
                await provision_users_batch(
                    db,
                    users,
                    panels,
                    create_timeout=12.0,
                    concurrency=16,
                    overall_timeout=90.0,
                )
            await db.commit()
        # Session closed — hydrate each user without holding the batch connection.
        for uid in user_ids:
            try:
                await hydrate_share_links_pool_safe(int(uid))
            except Exception:  # noqa: BLE001
                logger.warning("bg hydrate user_id=%s failed", uid, exc_info=True)
        try:
            invalidate_user_feed_cache(*user_ids)
        except Exception:  # noqa: BLE001
            pass
        await heal_failed_panel_accounts_batch(limit_users=max(10, len(user_ids)))
        finish_job_id(
            job_id,
            ok=n_users,
            message=f"اضافه به ساب تمام شد — {n_users} کاربر",
        )
    except Exception:  # noqa: BLE001
        logger.exception("bg users provision failed n=%s", len(user_ids))
        finish_job_id(job_id, failed=1, message="اضافه به ساب ناموفق بود")


async def reset_user_traffic_on_panels(
    db: AsyncSession,
    user: User,
    *,
    prefer_types: set[PanelType] | None = None,
    panel_ids: set[int] | None = None,
    remote_timeout: float = 7,
    sync_after: bool = True,
    sync_only_types: set[PanelType] | None = None,
    sync_remote_timeout: float = 7,
    concurrency: int = 20,
) -> list[dict]:
    """Reset used traffic on every remote panel in parallel, then clear local counters.

    Returns per-panel {panel_id, panel_name, ok, error}.
    Failed remotes are marked status=error so UI «خطاها» can retry.
    """
    result = await db.execute(
        select(PanelAccount)
        .where(PanelAccount.user_id == user.id)
        .options(selectinload(PanelAccount.panel))
    )
    accounts = list(result.scalars().all())
    if prefer_types:
        accounts = [
            a
            for a in accounts
            if a.panel is not None and a.panel.type in prefer_types
        ]
    if panel_ids is not None:
        want = {int(x) for x in panel_ids}
        accounts = [a for a in accounts if int(a.panel_id) in want]

    sem = asyncio.Semaphore(max(1, int(concurrency)))

    async def _one(account: PanelAccount) -> dict:
        panel = account.panel
        name = panel.name if panel else f"#{account.panel_id}"
        if not panel or not panel.is_active:
            return {
                "panel_id": account.panel_id,
                "panel_name": name,
                "ok": False,
                "error": "پنل غیرفعال",
            }
        if account.status == PanelAccountStatus.deleted:
            return {
                "panel_id": account.panel_id,
                "panel_name": name,
                "ok": True,
                "error": None,
            }
        uname = (account.remote_username or user.username or "").strip()
        rid = account.remote_id or account.remote_username or uname
        # Astra: same-session reset (no SQLite lock / no xray unless enable flips)
        if panel.type == PanelType.astra:
            from app.services import astra_node as astra_node_svc

            try:
                client = await astra_node_svc.reset_client_usage(
                    db,
                    panel,
                    uname,
                    re_enable=True,
                    rebuild=True,
                    sync_nginx=False,
                )
                if not client and rid and str(rid) != uname:
                    client = await astra_node_svc.reset_client_usage(
                        db,
                        panel,
                        str(rid),
                        re_enable=True,
                        rebuild=True,
                        sync_nginx=False,
                    )
                ok = client is not None
                err = None if ok else "user not found"
            except Exception as exc:  # noqa: BLE001
                ok = False
                err = _exc_msg(exc)
            account.used_traffic = 0
            account.last_remote_raw = 0
            account.coeff_anchor_raw = 0
            account.coeff_anchor_weighted = 0
            if ok:
                account.status = PanelAccountStatus.active
                account.error_message = None
                account.last_sync_at = datetime.now(timezone.utc)
            else:
                account.status = PanelAccountStatus.error
                account.error_message = _format_remote_error(
                    panel,
                    action="بازنشانی مصرف",
                    err=err or "بازنشانی آسترا ناموفق",
                    username=uname,
                )
            return {
                "panel_id": account.panel_id,
                "panel_name": name,
                "ok": ok,
                "error": err,
            }

        adapter = get_adapter(panel)
        try:
            async with sem:
                res = await asyncio.wait_for(
                    adapter.reset_usage(uname, rid), timeout=remote_timeout
                )
        except Exception as exc:  # noqa: BLE001
            res = _fail_result(_exc_msg(exc))
        finally:
            try:
                await adapter.close()  # type: ignore[attr-defined]
            except Exception:
                pass
        account.used_traffic = 0
        account.last_remote_raw = 0
        account.coeff_anchor_raw = 0
        account.coeff_anchor_weighted = 0
        if res.success:
            account.status = PanelAccountStatus.active
            account.error_message = None
            account.last_sync_at = datetime.now(timezone.utc)
            return {
                "panel_id": account.panel_id,
                "panel_name": name,
                "ok": True,
                "error": None,
            }
        # Keep local zeros; mark error so UI «خطاها» + retry works
        err = res.error or "بازنشانی روی پنل ناموفق"
        account.status = PanelAccountStatus.error
        account.error_message = _format_remote_error(
            panel,
            action="بازنشانی مصرف",
            err=err,
            username=uname,
        )
        return {
            "panel_id": account.panel_id,
            "panel_name": name,
            "ok": False,
            "error": err,
        }

    # Astra accounts are sequential (shared session); foreign remotes parallel.
    astra_accounts = [a for a in accounts if a.panel and a.panel.type == PanelType.astra]
    other_accounts = [
        a for a in accounts if not a.panel or a.panel.type != PanelType.astra
    ]
    outcomes: list[dict] = []
    for a in astra_accounts:
        outcomes.append(await _one(a))
    if other_accounts:
        outcomes.extend(await asyncio.gather(*[_one(a) for a in other_accounts]))
    # Always clear Astra-side user totals even if only a subset of panels was reset
    if panel_ids is None:
        user.lifetime_used_traffic = int(user.lifetime_used_traffic or 0) + int(
            user.used_traffic or 0
        )
        user.used_traffic = 0
        if user.status == UserStatus.limited:
            user.status = UserStatus.active
        # Zero ALL panel accounts locally so weighted usage is 0 immediately
        all_acc_result = await db.execute(
            select(PanelAccount)
            .where(PanelAccount.user_id == user.id)
            .options(selectinload(PanelAccount.panel))
        )
        all_accounts = list(all_acc_result.scalars().all())
        for account in all_accounts:
            if account.status == PanelAccountStatus.deleted:
                continue
            account.used_traffic = 0
            account.last_remote_raw = 0
            account.coeff_anchor_raw = 0
            account.coeff_anchor_weighted = 0
            if account.status != PanelAccountStatus.active:
                account.status = PanelAccountStatus.active
            if (account.error_message or "").startswith("ASTRA_QUOTA_FROZEN"):
                account.error_message = None
    else:
        all_acc_result = await db.execute(
            select(PanelAccount)
            .where(PanelAccount.user_id == user.id)
            .options(selectinload(PanelAccount.panel))
        )
        all_accounts = list(all_acc_result.scalars().all())
    await db.flush()
    ok_ids = {int(o["panel_id"]) for o in outcomes if o.get("ok")}
    fail_by_pid = {
        int(o["panel_id"]): o for o in outcomes if not o.get("ok")
    }
    if sync_after and ok_ids:
        # Clear circuits so re-enable isn't skipped right after reset timeouts.
        try:
            from app.core.panel_circuit import clear_panel_circuit

            for pid in ok_ids:
                clear_panel_circuit(int(pid))
        except Exception:  # noqa: BLE001
            pass
        # Re-enable / push caps only on panels that reset OK (skip failures)
        await sync_modify_user(
            db,
            user,
            only_types=sync_only_types,
            only_panel_ids=ok_ids,
            remote_timeout=sync_remote_timeout,
            skip_nginx_sync=True,
            freeze_fast=False,
        )
        # Re-zero after modify (some remotes echo stale used)
        for account in all_accounts:
            if account.status == PanelAccountStatus.deleted:
                continue
            if int(account.panel_id) in ok_ids:
                account.used_traffic = 0
                account.last_remote_raw = 0
                account.coeff_anchor_raw = 0
                account.coeff_anchor_weighted = 0
                if account.status != PanelAccountStatus.active:
                    account.status = PanelAccountStatus.active
                if (account.error_message or "").startswith("ASTRA_QUOTA_FROZEN"):
                    account.error_message = None
        # Keep reset failures visible in «خطاها» even if modify touched them
        for account in all_accounts:
            fr = fail_by_pid.get(int(account.panel_id))
            if not fr:
                continue
            uname = (account.remote_username or user.username or "").strip()
            account.status = PanelAccountStatus.error
            account.error_message = _format_remote_error(
                account.panel,
                action="بازنشانی مصرف",
                err=fr.get("error") or "بازنشانی روی پنل ناموفق",
                username=uname,
            )
    account_coeffs = await account_coefficients_for_user(db, user, all_accounts)
    _assign_user_used_traffic(
        user,
        await _weighted_total(all_accounts, account_coeffs),
        allow_shrink=True,
    )
    await db.flush()
    return list(outcomes)


async def sync_modify_user_background(
    user_id: int,
    *,
    exclude_types: set[PanelType] | None = None,
    only_types: set[PanelType] | None = None,
) -> None:
    """Best-effort remote sync after a fast Astra-local edit/reset.

    Own short-lived session — never inherits a request ``Depends(get_db)``
    session (that caused InterfaceError after the request closed the conn).
    """
    from app.core.database import AsyncSessionLocal
    from app.services.ops_progress import finish_job_id, start_job
    from app.services.users import load_user

    job_id = start_job(
        "sync_modify",
        f"همگام‌سازی محدودیت روی پنل‌ها (کاربر #{int(user_id)})",
        total=1,
        message="در حال اعمال وضعیت/حجم روی پنل‌های ریموت…",
    )
    try:
        async with AsyncSessionLocal() as db:
            result = await db.execute(select(User).where(User.id == user_id))
            row = result.scalar_one_or_none()
            if not row:
                finish_job_id(job_id, message="کاربر پیدا نشد")
                return
            uname = str(row.username or "")
            user = await load_user(db, uname)
            if not user:
                finish_job_id(job_id, message="کاربر پیدا نشد")
                return
            try:
                await sync_modify_user(
                    db,
                    user,
                    only_types=only_types,
                    exclude_types=exclude_types,
                    remote_timeout=20,
                    skip_nginx_sync=True,
                )
                # sync_modify may have closed the session on freeze path
                try:
                    if db.is_active:
                        await db.commit()
                except Exception:  # noqa: BLE001
                    pass
            except Exception as exc:  # noqa: BLE001
                if "connection is closed" in str(exc).lower():
                    # Freeze path already remounted marks — treat as soft ok.
                    finish_job_id(job_id, ok=1, message="همگام‌سازی (اتصال بسته شد)")
                    return
                raise
        finish_job_id(job_id, ok=1, message="همگام‌سازی پنل‌ها تمام شد")
    except Exception as exc:  # noqa: BLE001
        if "connection is closed" in str(exc).lower():
            finish_job_id(job_id, ok=1, message="همگام‌سازی تمام شد")
            return
        logger.exception("background sync_modify failed user_id=%s", user_id)
        finish_job_id(job_id, failed=1, message="همگام‌سازی پنل‌ها ناموفق بود")


async def sync_modify_users_background(user_ids: list[int]) -> None:
    """Unfreeze/re-push remotes after batch quota flips (limited→active)."""
    from app.services.ops_progress import bump_job, finish_job_id, start_job

    ids = list(dict.fromkeys(int(x) for x in user_ids if x))[:80]
    if not ids:
        return
    # One dashboard job for the batch (avoid flooding with per-user cards)
    job_id = start_job(
        "sync_modify",
        f"همگام‌سازی محدودیت روی پنل‌ها ({len(ids)} کاربر)",
        total=len(ids),
        message="در حال اعمال وضعیت/حجم روی پنل‌های ریموت…",
    )
    ok = 0
    failed = 0
    for uid in ids:
        try:
            # Direct path without nested per-user ops cards
            from app.core.database import AsyncSessionLocal
            from app.services.users import load_user

            async with AsyncSessionLocal() as db:
                result = await db.execute(select(User).where(User.id == uid))
                row = result.scalar_one_or_none()
                if not row:
                    bump_job(job_id, ok=False)
                    failed += 1
                    continue
                user = await load_user(db, row.username)
                if not user:
                    bump_job(job_id, ok=False)
                    failed += 1
                    continue
                await sync_modify_user(
                    db,
                    user,
                    remote_timeout=20,
                    skip_nginx_sync=True,
                )
                await db.commit()
            bump_job(job_id, ok=True)
            ok += 1
        except Exception:  # noqa: BLE001
            bump_job(job_id, ok=False)
            failed += 1
            logger.debug("batch sync_modify failed user_id=%s", uid, exc_info=True)
    finish_job_id(
        job_id,
        ok=ok,
        failed=failed,
        message=(
            f"همگام‌سازی پنل‌ها تمام شد — {ok} موفق"
            + (f" · {failed} خطا" if failed else "")
        ),
    )


async def reset_remotes_background(
    user_id: int, *, exclude_types: set[PanelType] | None = None
) -> None:
    """Reset + re-push quota on foreign remotes after a fast Astra reset."""
    from app.adapters.http_utils import is_emfile_err
    from app.core.database import AsyncSessionLocal
    from app.services.users import load_user

    try:
        async with AsyncSessionLocal() as db:
            result = await db.execute(select(User).where(User.id == user_id))
            row = result.scalar_one_or_none()
            if not row:
                return
            user = await load_user(db, row.username)
            if not user:
                return
            # Reset only non-excluded panels, then push caps
            result = await db.execute(
                select(PanelAccount)
                .where(PanelAccount.user_id == user.id)
                .options(selectinload(PanelAccount.panel))
            )
            accounts = list(result.scalars().all())
            targets = [
                a
                for a in accounts
                if a.panel
                and a.panel.is_active
                and a.status != PanelAccountStatus.deleted
                and (not exclude_types or a.panel.type not in exclude_types)
            ]
            sem = asyncio.Semaphore(24)

            async def _one(account: PanelAccount) -> dict:
                panel = account.panel
                if not panel:
                    return {
                        "panel_id": account.panel_id,
                        "ok": False,
                        "error": "no panel",
                    }
                uname = (account.remote_username or user.username or "").strip()
                rid = account.remote_id or account.remote_username or uname
                ok = False
                err: str | None = None
                async with sem:
                    adapter = get_adapter(panel)
                    try:
                        for attempt in range(3):
                            try:
                                res = await asyncio.wait_for(
                                    adapter.reset_usage(uname, rid), timeout=10
                                )
                                ok = bool(res.success)
                                err = None if ok else (res.error or "reset failed")
                                if ok:
                                    break
                                if attempt < 2 and is_emfile_err(err):
                                    reset = getattr(adapter, "_reset_client", None)
                                    if callable(reset):
                                        try:
                                            await reset()
                                        except Exception:
                                            pass
                                    await asyncio.sleep(0.35 + attempt * 0.2)
                                    continue
                                if attempt < 2:
                                    try:
                                        await adapter.close()  # type: ignore[attr-defined]
                                    except Exception:
                                        pass
                                    await asyncio.sleep(0.3)
                                    adapter = get_adapter(panel)
                            except Exception as exc:  # noqa: BLE001
                                ok = False
                                err = _exc_msg(exc)
                                if attempt < 2 and is_emfile_err(exc):
                                    reset = getattr(adapter, "_reset_client", None)
                                    if callable(reset):
                                        try:
                                            await reset()
                                        except Exception:
                                            pass
                                    await asyncio.sleep(0.35 + attempt * 0.2)
                                    continue
                                break
                    finally:
                        try:
                            await adapter.close()  # type: ignore[attr-defined]
                        except Exception:
                            pass
                account.used_traffic = 0
                account.coeff_anchor_raw = 0
                account.coeff_anchor_weighted = 0
                # Clear freeze mark so sync_modify re-enables disabled remotes
                if (account.error_message or "") == "ASTRA_QUOTA_FROZEN":
                    account.error_message = None
                if not ok and err:
                    low = err.lower()
                    if "admin is limited" in low or "write actions blocked" in low:
                        meta = dict(panel.meta or {})
                        meta["pg_admin_write_blocked"] = True
                        meta["pg_admin_write_blocked_at"] = datetime.now(
                            timezone.utc
                        ).isoformat()
                        meta["pg_admin_write_blocked_err"] = err[:200]
                        panel.meta = meta
                        account.status = PanelAccountStatus.error
                        account.error_message = (
                            "ادمین پنل پاسارگاد محدود شده — بازنشانی/قطع روی این پنل ممکن نیست"
                        )
                return {
                    "panel_id": account.panel_id,
                    "panel_name": panel.name,
                    "panel_type": getattr(panel.type, "value", str(panel.type)),
                    "ok": ok,
                    "error": err,
                }

            outcomes: list[dict] = []
            if targets:
                outcomes = list(await asyncio.gather(*[_one(a) for a in targets]))
            fail_n = sum(1 for o in outcomes if not o.get("ok"))
            if fail_n:
                logger.warning(
                    "reset_remotes user_id=%s ok=%s fail=%s",
                    user_id,
                    len(outcomes) - fail_n,
                    fail_n,
                )
            ok_ids = {int(o["panel_id"]) for o in outcomes if o.get("ok")}
            if ok_ids:
                await sync_modify_user(
                    db,
                    user,
                    exclude_types=exclude_types,
                    only_panel_ids=ok_ids,
                    remote_timeout=20,
                    skip_nginx_sync=True,
                )
            # Zero again after re-enable push (some remotes report stale used)
            for account in accounts:
                if account.status == PanelAccountStatus.deleted:
                    continue
                account.used_traffic = 0
                account.coeff_anchor_raw = 0
                account.coeff_anchor_weighted = 0
            user.used_traffic = 0
            if user.status == UserStatus.limited:
                user.status = UserStatus.active
            await db.commit()
    except Exception:  # noqa: BLE001
        logger.exception("background reset remotes failed user_id=%s", user_id)


async def _remount_freeze_marks(
    user_id: int,
    account_flags: list[tuple[int, bool]],
) -> None:
    """Persist ASTRA_QUOTA_FROZEN on a fresh session after a poisoned freeze TX."""
    from app.core.database import AsyncSessionLocal
    from app.services.panel_usage_bulk import QUOTA_FROZEN_MARK

    if not account_flags:
        return
    async with AsyncSessionLocal() as sdb:
        status = await sdb.scalar(
            select(User.status).where(User.id == user_id).with_for_update()
        )
        if status not in (UserStatus.limited, UserStatus.expired, UserStatus.disabled):
            return
        result = await sdb.execute(
            select(PanelAccount).where(PanelAccount.user_id == int(user_id))
        )
        by_id = {int(a.id): a for a in result.scalars().all()}
        for aid, ok in account_flags:
            acc = by_id.get(int(aid))
            if acc is None or acc.status == PanelAccountStatus.deleted:
                continue
            # Always strip share links on freeze remount so /sub cannot keep
            # handing out configs while a remote disable is still retrying.
            try:
                acc.links = []
            except Exception:  # noqa: BLE001
                pass
            if hasattr(acc, "links_by_group"):
                try:
                    acc.links_by_group = None
                except Exception:  # noqa: BLE001
                    pass
            if ok:
                acc.status = PanelAccountStatus.active
                acc.error_message = QUOTA_FROZEN_MARK
        await sdb.commit()


async def sync_modify_user(
    db: AsyncSession,
    user: User,
    *,
    only_types: set[PanelType] | None = None,
    exclude_types: set[PanelType] | None = None,
    only_panel_ids: set[int] | None = None,
    remote_timeout: float = 25,
    skip_nginx_sync: bool = False,
    freeze_fast: bool = False,
) -> None:
    """Push status + shared remaining quota to every remote panel account.

    When Astra is limited/expired/disabled, every panel type (Marzban / PasarGuard /
    Sanaei / Rebecca / Astra) must receive the freeze. freeze_fast=True cuts all
    remotes in parallel with a ~1s budget (next watch cycle retries misses).
    """
    # Snapshot before any release_db_txn — logging must not touch expired ORM.
    uname_safe = str(getattr(user, "username", None) or "")
    uid_safe = int(getattr(user, "id", 0) or 0)
    result = await db.execute(
        select(PanelAccount)
        .where(PanelAccount.user_id == user.id)
        .options(selectinload(PanelAccount.panel))
    )
    accounts = list(result.scalars().all())
    if only_panel_ids is not None:
        want = {int(x) for x in only_panel_ids}
        accounts = [a for a in accounts if int(a.panel_id) in want]

    ug = await db.execute(select(UserGroup.group_id).where(UserGroup.user_id == user.id))
    group_ids = [row[0] for row in ug.all()]
    claim_cfg: dict[tuple[int, int], dict] = {}
    panel_ids_in_groups: set[int] = set()
    if group_ids:
        for panel, cfg, gid in await resolve_panels_for_groups(db, group_ids):
            claim_cfg[(int(panel.id), int(gid))] = dict(cfg or {})
            panel_ids_in_groups.add(int(panel.id))

    account_coeffs = await account_coefficients_for_user(db, user, accounts)
    weighted = await _weighted_total(accounts, account_coeffs)
    _assign_user_used_traffic(user, weighted)
    # Unique live panels — split remaining budget so multi-config can't N× overshoot.
    active_panel_n = max(
        1,
        len(
            {
                int(a.panel_id)
                for a in _active_accounts(accounts)
                if a.panel is not None and bool(getattr(a.panel, "is_active", True))
            }
        ),
    )

    blocked = may_freeze(user)

    jobs: list[tuple[PanelAccount, Panel, UserPayload]] = []
    for account in accounts:
        panel = account.panel
        if not panel or not panel.is_active:
            continue
        if account.status == PanelAccountStatus.deleted:
            continue
        gid = int(getattr(account, "group_id", 0) or 0)
        claim_key = (int(account.panel_id), gid) if gid else None
        in_groups = (
            (claim_key in claim_cfg)
            if claim_key
            else (int(account.panel_id) in panel_ids_in_groups)
        )
        # Skip orphan panel rows (no longer in user's groups) unless freezing all
        if not in_groups and not blocked:
            if account.status == PanelAccountStatus.error and not (account.links or []):
                account.status = PanelAccountStatus.deleted
                account.error_message = None
            continue
        # Still push disable/limits to error accounts — they often exist on remote
        if claim_key and claim_key in claim_cfg:
            cfg = dict(claim_cfg[claim_key])
        else:
            # Legacy NULL group_id: pick any claim config for this panel
            cfg = next(
                (dict(c) for (pid, _g), c in claim_cfg.items() if pid == account.panel_id),
                {},
            )
        if only_types is not None and panel.type not in only_types:
            continue
        if exclude_types is not None and panel.type in exclude_types:
            continue
        rem_name = (account.remote_username or uname_safe or "").strip()
        # Expired/limited: never-created Astra rows are already offline — mark frozen
        # so watch does not burn cycles, and skip shared-session upserts that poison
        # the DB transaction (PendingRollbackError wiped successful PG freezes).
        if (
            blocked
            and panel.type == PanelType.astra
            and not (account.remote_username or "").strip()
            and not (account.links or [])
        ):
            from app.services.panel_usage_bulk import QUOTA_FROZEN_MARK

            account.error_message = QUOTA_FROZEN_MARK
            continue
        payload = build_user_payload(
            user,
            uuid=account.uuid,
            panel_config=cfg,
            used_weighted_total=weighted,
            used_raw_on_panel=int(account.used_traffic or 0),
            remote_username=rem_name,
            active_panel_count=active_panel_n,
        )
        # Hard cut: remotes treat "limited" inconsistently — force disabled so
        # Marzban / Sanaei / Rebecca / PasarGuard all stop traffic immediately.
        if blocked:
            payload.status = "disabled"
        # PasarGuard disable API needs numeric by-id — pass through stored remote_id
        rid = (account.remote_id or "").strip()
        if rid:
            payload.config = {**(payload.config or {}), "_remote_id": rid}
        # Quota cut: PasarGuard must hit /disabled first; skip heavy PUT on freeze
        if blocked and panel.type == PanelType.pasarguard:
            payload.config = {
                **(payload.config or {}),
                "_freeze_only": True,
            }
        # Quota-only Astra upserts: skip nginx; xray reload only if enable flips
        if panel.type == PanelType.astra and skip_nginx_sync:
            payload.config = {
                **(payload.config or {}),
                "_astra_skip_nginx": True,
            }
        jobs.append((account, panel, payload))

    sem = _remote_sem()

    async def _remote(
        panel: Panel,
        payload: UserPayload,
        account: PanelAccount,
        *,
        timeout: float = 25,
    ) -> AdapterResult:
        # Fast freeze: one short shot so every panel is cut in ~1s.
        # Misses retry on the next 3s watch cycle (account marked error).
        if freeze_fast:
            attempts = 1
        elif blocked:
            attempts = 3
        else:
            attempts = 1
        last = _fail_result("modify failed")
        gid = int(getattr(account, "group_id", 0) or 0) or None
        for i in range(attempts):
            adapter = get_adapter(panel)
            try:
                async with sem:
                    # Parallel PUT on every known name (base / _g* / _p* / uuid).
                    # NEVER create here — volume edits must update live remotes.
                    last = await _modify_user_all_names(
                        adapter,
                        payload,
                        astra_username=uname_safe,
                        panel_id=int(panel.id),
                        group_id=gid,
                        remote_username=(account.remote_username or "").strip()
                        or None,
                        remote_id=(account.remote_id or "").strip() or None,
                        uuid=(account.uuid or "").strip() or None,
                        timeout=timeout,
                    )
                if last.success:
                    return last
                logger.warning(
                    "sync_modify no-create panel=%s user=%s remote=%s err=%s",
                    getattr(panel, "name", panel.id),
                    uname_safe,
                    (account.remote_username or payload.username or "")[:40],
                    (last.error or "")[:160],
                )
            except Exception as e:  # noqa: BLE001
                last = _fail_result(_exc_msg(e))
            finally:
                try:
                    await adapter.close()  # type: ignore[attr-defined]
                except Exception:
                    pass
            if i + 1 < attempts:
                await asyncio.sleep(0.2)
        return last

    async def _astra_inline(
        panel: Panel, payload: UserPayload
    ) -> AdapterResult:
        """Apply Astra upsert on the SAME db session (avoids SQLite lock/timeout)."""
        from app.services import astra_node as astra_node_svc

        try:
            enable = (payload.status or "active").lower() in ("active", "on_hold")
            limit_ip = 0
            cfg = payload.config or {}
            try:
                limit_ip = max(0, int(cfg.get("limit_ip", cfg.get("ip_limit", 0)) or 0))
            except (TypeError, ValueError):
                limit_ip = 0
            client = await astra_node_svc.upsert_client(
                db,
                panel,
                email=payload.username,
                uuid=payload.uuid,
                data_limit=int(payload.data_limit or 0),
                expire=int(payload.expire or 0),
                enable=enable,
                limit_ip=limit_ip,
                rebuild=True,
                sync_nginx=False,
            )
            used = int(client.used_up or 0) + int(client.used_down or 0)
            # Soft quota without full client_usage_and_links (no extra rebuilds)
            if (
                enable
                and int(payload.data_limit or 0) > 0
                and used >= int(payload.data_limit or 0)
                and client.enable
            ):
                client.enable = False
                await db.flush()
                await astra_node_svc.rebuild_xray_config(
                    db, panel, sync_nginx=False
                )
            return AdapterResult(
                success=True,
                remote_username=payload.username,
                remote_id=str(client.id),
                uuid=client.uuid,
                links=[],
                used_traffic=used,
            )
        except Exception as e:  # noqa: BLE001
            logger.exception("astra inline modify failed panel=%s", panel.id)
            return _fail_result(_exc_msg(e))

    if not jobs:
        await db.flush()
        return

    astra_jobs = [j for j in jobs if j[1].type == PanelType.astra]
    other_jobs = [j for j in jobs if j[1].type != PanelType.astra]

    results_by_key: dict[tuple[int, int], AdapterResult] = {}
    now = datetime.now(timezone.utc)
    from app.services.panel_usage_bulk import QUOTA_FROZEN_MARK

    def _apply_one(
        account: PanelAccount,
        panel: Panel,
        payload: UserPayload,
        res: AdapterResult,
    ) -> None:
        if res.success:
            account.status = PanelAccountStatus.active
            account.remote_username = (
                res.remote_username
                or payload.username
                or account.remote_username
                or uname_safe
            )
            account.remote_id = res.remote_id or account.remote_id
            if res.uuid:
                account.uuid = res.uuid
            if res.links:
                account.links = res.links
            if res.used_traffic is not None and int(res.used_traffic) >= 0:
                # Trust a successful remote fetch — including real resets to 0.
                # Failed fetches never reach here (res.success). The old
                # max(prev, got==0) made Pasarguard/Marzban resets look like
                # no-ops and kept pre-reset volume on the sub.
                got = int(res.used_traffic or 0)
                before = int(account.used_traffic or 0)
                last = getattr(account, "last_remote_raw", None)
                last_i = int(last) if last is not None else None
                # Worker meter_cache can still return a pre-reset peak after we
                # already stored a low watermark — do not revive it.
                stale_revive = (
                    account.last_sync_at is not None
                    and last_i is not None
                    and last_i <= 50 * 1024 * 1024
                    and got >= last_i + 200 * 1024 * 1024
                    and got > before
                )
                if not stale_revive:
                    account.used_traffic = max(int(account.used_traffic or 0), got)
                    if hasattr(account, "last_remote_raw"):
                        account.last_remote_raw = got
            account.error_message = QUOTA_FROZEN_MARK if blocked else None
            account.last_sync_at = now
            # Never dirty panels.last_ok_at during freeze: long HTTP leaves the
            # asyncpg connection idle→closed, then UPDATE panels poisons the TX
            # and rolls back every ASTRA_QUOTA_FROZEN mark (remotes stay "active").
            if panel is not None and not blocked:
                panel.last_ok_at = now
            if blocked:
                # Drop share links immediately so /sub cannot keep handing configs
                # out while a few remotes are still finishing disable.
                try:
                    account.links = []
                except Exception:  # noqa: BLE001
                    pass
                if hasattr(account, "links_by_group"):
                    try:
                        account.links_by_group = None
                    except Exception:  # noqa: BLE001
                        pass
            return
        had_links = bool(account.links)
        was_ok = account.status == PanelAccountStatus.active and had_links
        msg = _format_remote_error(
            panel,
            action="به‌روزرسانی / ساخت",
            err=res.error or "به‌روزرسانی پنل ناموفق",
            username=payload.username,
        )
        if blocked:
            # Always strip share links on exhaust — /sub must not keep serving
            # configs while a remote disable is still timing out / retrying.
            try:
                account.links = []
            except Exception:  # noqa: BLE001
                pass
            if hasattr(account, "links_by_group"):
                try:
                    account.links_by_group = None
                except Exception:  # noqa: BLE001
                    pass
            # A proxy or an alias can return 404 while the real account is live.
            account.status = PanelAccountStatus.error
            account.error_message = msg
            logger.warning(
                "failed to freeze remote user=%s panel=%s: %s",
                uname_safe,
                account.panel_id,
                msg,
            )
        elif was_ok and not _is_not_found_err(res.error):
            account.error_message = None
            logger.warning(
                "soft modify fail kept active user=%s panel=%s: %s",
                uname_safe,
                account.panel_id,
                msg,
            )
        else:
            account.status = PanelAccountStatus.error
            account.error_message = msg

    # Release the DB connection BEFORE long HTTP — idle asyncpg dies mid-gather
    # and the later freeze/commit then fails with InterfaceError (connection closed).
    # Critical: always end the txn before remotes — not only on freeze.
    freeze_closed = False
    if other_jobs:
        from app.core.database import release_db_txn

        # Materialize scalars + detach BEFORE close so parallel _remote
        # never hits DetachedInstanceError on expired account/panel attrs.
        detached_jobs: list[tuple[PanelAccount, object, UserPayload]] = []
        for account, panel, payload in other_jobs:
            try:
                _ = (
                    int(account.id),
                    int(account.panel_id),
                    int(getattr(account, "group_id", 0) or 0),
                    (account.remote_username or ""),
                    (account.remote_id or ""),
                    (account.uuid or ""),
                )
                frozen_panel = _freeze_panel_for_bg(panel)
                db.expunge(account)
                detached_jobs.append((account, frozen_panel, payload))
            except Exception:  # noqa: BLE001
                detached_jobs.append((account, panel, payload))
        other_jobs = detached_jobs
        try:
            await release_db_txn(db)
        except Exception:  # noqa: BLE001
            pass
        if blocked:
            try:
                await db.close()
                freeze_closed = True
            except Exception:  # noqa: BLE001
                freeze_closed = False

    # Foreign remotes first (HTTP) — commit when freezing so an Astra DB
    # failure cannot roll back successful PasarGuard /disabled cuts.
    if other_jobs:
        other_res = await asyncio.gather(
            *[
                _remote(panel, payload, account, timeout=remote_timeout)
                for account, panel, payload in other_jobs
            ]
        )
        if freeze_closed:
            # Session was closed to free the pool — remount marks only.
            try:
                await _remount_freeze_marks(
                    uid_safe,
                    [
                        (
                            int(account.id),
                            bool(res.success),
                        )
                        for (account, _p, _pl), res in zip(other_jobs, other_res)
                    ],
                )
            except Exception:  # noqa: BLE001
                logger.exception(
                    "remount freeze marks failed user=%s", uname_safe or uid_safe
                )
            for (account, panel, payload), res in zip(other_jobs, other_res):
                results_by_key[(int(account.panel_id), int(account.id))] = res
        else:
            for (account, panel, payload), res in zip(other_jobs, other_res):
                results_by_key[(int(account.panel_id), int(account.id))] = res
                _apply_one(account, panel, payload, res)
            if blocked:
                try:
                    await db.commit()
                except Exception:  # noqa: BLE001
                    logger.exception(
                        "freeze commit after foreign remotes failed user=%s",
                        uname_safe or uid_safe,
                    )
                    try:
                        await db.rollback()
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        await _remount_freeze_marks(
                            uid_safe,
                            [
                                (
                                    int(account.id),
                                    bool(res.success),
                                )
                                for (account, _p, _pl), res in zip(
                                    other_jobs, other_res
                                )
                            ],
                        )
                    except Exception:  # noqa: BLE001
                        logger.exception(
                            "remount freeze marks failed user=%s",
                            uname_safe or uid_safe,
                        )
            else:
                await db.flush()

    if freeze_closed:
        # Foreign freeze already remounted; finish Astra cuts in short sessions.
        if astra_jobs:
            from app.core.database import AsyncSessionLocal as _ASL

            for account, panel, payload in astra_jobs:
                try:
                    async with _ASL() as sdb:
                        p = await sdb.get(Panel, int(panel.id))
                        if p is None:
                            continue
                        # Reuse inline upsert against a fresh session.
                        from app.services import astra_node as astra_node_svc

                        enable = (payload.status or "active").lower() in (
                            "active",
                            "on_hold",
                        )
                        await astra_node_svc.upsert_client(
                            sdb,
                            p,
                            email=payload.username,
                            uuid=payload.uuid,
                            data_limit=int(payload.data_limit or 0),
                            expire=int(payload.expire or 0),
                            enable=enable,
                            rebuild=True,
                            sync_nginx=False,
                        )
                        await sdb.commit()
                        results_by_key[(int(account.panel_id), int(account.id))] = (
                            AdapterResult(success=True)
                        )
                except Exception as exc:  # noqa: BLE001
                    results_by_key[(int(account.panel_id), int(account.id))] = (
                        _fail_result(_exc_msg(exc))
                    )
        return

    for account, panel, payload in astra_jobs:
        try:
            res = await _astra_inline(panel, payload)
        except Exception as exc:  # noqa: BLE001
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
            res = _fail_result(_exc_msg(exc))
        results_by_key[(int(account.panel_id), int(account.id))] = res
        _apply_one(account, panel, payload, res)
        if blocked:
            try:
                await db.commit()
            except Exception:  # noqa: BLE001
                try:
                    await db.rollback()
                except Exception:  # noqa: BLE001
                    pass

    if astra_jobs and not skip_nginx_sync and not blocked:
        try:
            from app.services import astra_node as astra_node_svc

            await astra_node_svc.sync_nginx_ws_upstreams(db)
        except Exception:  # noqa: BLE001
            logger.debug("astra nginx sync after modify failed", exc_info=True)

    await db.flush()
    # Recompute weighted usage after any raw changes (existing panels unchanged)
    account_coeffs = await account_coefficients_for_user(db, user, accounts)
    _assign_user_used_traffic(
        user, await _weighted_total(accounts, account_coeffs)
    )
    await db.flush()


def _remote_username_candidates(
    *,
    astra_username: str,
    remote_username: str | None,
    remote_id: str | None,
    uuid: str | None,
    panel_id: int,
    group_id: int | None,
) -> list[str]:
    """Remote names to try — exact stored first, then lowercase / aliases.

    Case variants of the same name are NOT both probed (panels are
    case-sensitive; spraying ``Fastt_x`` + ``fastt_x`` caused mass 404 noise).
    """
    out: list[str] = []
    seen: set[str] = set()
    seen_fold: set[str] = set()

    def add(val: str | None, *, exact: bool = False) -> None:
        s = (val or "").strip()
        if not s:
            return
        if not exact:
            s = sanitize_remote_username(s)
        fold = s.casefold()
        if s in seen or fold in seen_fold:
            return
        seen.add(s)
        seen_fold.add(fold)
        out.append(s)

    # Exact DB/panel casing first (legacy mixed-case remotes).
    add(remote_username, exact=True)
    add(sanitize_remote_username(remote_username or astra_username))
    add(sanitize_remote_username(astra_username))
    if group_id is not None:
        try:
            add(make_group_remote_username(astra_username, int(group_id)))
        except Exception:  # noqa: BLE001
            pass
    try:
        add(make_remote_username_alias(astra_username, panel_id=int(panel_id), attempt=0))
    except Exception:  # noqa: BLE001
        pass
    rid = (remote_id or "").strip()
    # Username-like / uuid remote_id — not bare PasarGuard numeric id as username
    if rid and not rid.isdigit():
        add(rid, exact=True)
        add(rid)
    if uuid:
        add(uuid, exact=True)
        add(uuid)
    return out


# Back-compat alias used by delete purge path
_delete_username_candidates = _remote_username_candidates


async def _modify_user_all_names(
    adapter,
    payload: UserPayload,
    *,
    astra_username: str,
    panel_id: int,
    group_id: int | None,
    remote_username: str | None,
    remote_id: str | None,
    uuid: str | None,
    timeout: float,
) -> AdapterResult:
    """PUT known remote names — update existing, never create.

    Covers base / ``_g{group}`` / ``_p{panel}`` so volume edits hit the live
    account instead of minting a twin under a new alias.

    Freeze (``_freeze_only``) tries names sequentially to avoid multiplying
    PasarGuard by-id disable calls and exhausting FDs (Errno 24).
    """
    from dataclasses import replace

    names = _remote_username_candidates(
        astra_username=astra_username,
        remote_username=remote_username or payload.username,
        remote_id=remote_id,
        uuid=uuid,
        panel_id=int(panel_id),
        group_id=group_id,
    )
    if not names:
        names = [sanitize_remote_username(payload.username or astra_username)]

    freeze_only = bool((payload.config or {}).get("_freeze_only"))

    async def _one(name: str) -> AdapterResult:
        p = replace(payload, username=name, config=dict(payload.config or {}))
        result = await asyncio.wait_for(adapter.modify_user(p), timeout=timeout)
        # Older PasarGuard workers report failed ID lookups as ghost successes.
        if isinstance(result.raw, dict) and result.raw.get("astra_ghost_frozen"):
            return _fail_result("remote disable not confirmed")
        return result

    last = _fail_result("modify failed")
    if freeze_only:
        for name in names:
            try:
                res = await _one(name)
            except Exception as exc:  # noqa: BLE001
                last = _fail_result(_exc_msg(exc))
                continue
            if res.success:
                if not res.remote_username:
                    res.remote_username = name
                return res
            last = res
        return last

    # Cap parallel aliases — unbounded gather × many panels caused EMFILE
    batch = names[:3]
    results = await asyncio.gather(
        *[_one(n) for n in batch],
        return_exceptions=True,
    )
    for name, res in zip(batch, results):
        if isinstance(res, BaseException):
            if isinstance(res, asyncio.CancelledError):
                raise res
            last = _fail_result(_exc_msg(res))
            continue
        if res.success:
            if not res.remote_username:
                res.remote_username = name
            return res
        last = res
    return last


def _freeze_panel_for_bg(panel: Panel):
    """Plain copy so commit/expire cannot break background get_adapter()."""
    from types import SimpleNamespace

    _touch_panel_for_detach(panel)
    meta = panel.meta if isinstance(panel.meta, dict) else {}
    wid = getattr(panel, "worker_id", None)
    return SimpleNamespace(
        id=panel.id,
        type=panel.type,
        name=panel.name,
        is_active=bool(getattr(panel, "is_active", True)),
        base_url=panel.base_url,
        username=panel.username,
        password=panel.password,
        api_token=getattr(panel, "api_token", None),
        meta=dict(meta or {}),
        # Required so delete/modify bg jobs route through WorkerRoutedAdapter.
        worker_id=int(wid) if wid is not None else None,
    )


async def snapshot_user_delete_jobs(db: AsyncSession, user: User) -> list[dict]:
    """Capture panel remotes before CASCADE so background purge can finish them."""
    result = await db.execute(
        select(PanelAccount)
        .where(PanelAccount.user_id == user.id)
        .options(selectinload(PanelAccount.panel))
    )
    accounts = list(result.scalars().all())
    jobs: list[dict] = []
    for acc in accounts:
        # Kill share links immediately so /sub cannot hand out configs.
        try:
            acc.links = []
        except Exception:  # noqa: BLE001
            pass
        if hasattr(acc, "links_by_group"):
            try:
                acc.links_by_group = None
            except Exception:  # noqa: BLE001
                pass
        panel = acc.panel
        frozen = None
        if panel is not None:
            try:
                frozen = _freeze_panel_for_bg(panel)
            except Exception:  # noqa: BLE001
                frozen = None
        jobs.append(
            {
                "panel": frozen,
                "panel_id": int(acc.panel_id),
                "panel_name": (frozen.name if frozen else None)
                or (panel.name if panel else f"#{acc.panel_id}"),
                "panel_active": bool(getattr(frozen or panel, "is_active", True))
                if (frozen or panel)
                else False,
                "remote_username": (acc.remote_username or "").strip(),
                "remote_id": (acc.remote_id or "").strip() or None,
                "uuid": (acc.uuid or "").strip() or None,
                "group_id": int(acc.group_id) if acc.group_id is not None else None,
                "astra_username": str(user.username or ""),
            }
        )
    return jobs


async def purge_user_remotes_background(jobs: list[dict]) -> None:
    """Parallel remote wipe after Astra user row is already gone.

    Tries every alias/uuid candidate so edited users leave no usable configs.
    Does not touch the request DB session.
    """
    from app.services.ops_progress import bump_job, finish_job_id, start_job

    work = [j for j in (jobs or []) if j.get("panel") is not None]
    if not work:
        return
    uname = str((work[0].get("astra_username") or "?")[:40])
    job_id = start_job(
        "delete_user_remotes",
        f"حذف ریموت {uname}",
        total=len(work),
        message=f"حذف کانفیگ‌های {uname} از پنل‌ها…",
    )
    sem = asyncio.Semaphore(min(48, max(12, len(work))))
    ok_n = 0
    fail_n = 0
    skip_n = 0
    lock = asyncio.Lock()
    t0 = time.monotonic()

    async def _one(job: dict) -> None:
        nonlocal ok_n, fail_n, skip_n
        panel = job.get("panel")
        if panel is None:
            async with lock:
                skip_n += 1
            bump_job(job_id, ok=True)
            return
        active = bool(job.get("panel_active", True))
        timeout = 7.0 if active else 3.5
        names = _delete_username_candidates(
            astra_username=str(job.get("astra_username") or ""),
            remote_username=job.get("remote_username"),
            remote_id=job.get("remote_id"),
            uuid=job.get("uuid"),
            panel_id=int(job.get("panel_id") or 0),
            group_id=job.get("group_id"),
        )
        if not names:
            async with lock:
                skip_n += 1
            bump_job(job_id, ok=True)
            return

        rid = (job.get("remote_id") or job.get("uuid") or "").strip() or None
        ok = False
        last_err = ""
        adapter = get_adapter(panel)
        try:
            async with sem:
                for name in names:
                    for attempt in range(2):
                        try:
                            res = await asyncio.wait_for(
                                adapter.delete_user(name, rid or name),
                                timeout=timeout,
                            )
                            if res is not None and (
                                res.success or _is_not_found_err(res.error)
                            ):
                                ok = True
                                break
                            last_err = (res.error if res else "") or last_err
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:  # noqa: BLE001
                            last_err = _exc_msg(exc) or last_err
                            if _is_unreachable_err(last_err):
                                break
                        if attempt == 0:
                            await asyncio.sleep(0.12)
                    if ok:
                        break
                    if _is_unreachable_err(last_err):
                        break

                if not ok:
                    # Last resort: disable every candidate so nothing stays usable.
                    for name in names[:4]:
                        try:
                            payload = UserPayload(
                                username=name,
                                status="disabled",
                                data_limit=1,
                                expire=1,
                                uuid=job.get("uuid"),
                                config={
                                    "_remote_id": (str(rid or "")).strip(),
                                    "_freeze_only": True,
                                    "_astra_skip_nginx": True,
                                },
                            )
                            res2 = await asyncio.wait_for(
                                adapter.modify_user(payload),
                                timeout=timeout,
                            )
                            if res2 and (
                                res2.success or _is_not_found_err(res2.error)
                            ):
                                ok = True
                                break
                            if res2 is not None:
                                last_err = res2.error or last_err
                        except Exception as exc:  # noqa: BLE001
                            last_err = _exc_msg(exc) or last_err
        finally:
            try:
                await adapter.close()  # type: ignore[attr-defined]
            except Exception:
                pass

        if ok:
            async with lock:
                ok_n += 1
            bump_job(job_id, ok=True)
        elif (not active) or _is_unreachable_err(last_err):
            async with lock:
                skip_n += 1
            bump_job(job_id, ok=True)
            logger.info(
                "purge-user skip panel=%s user=%s err=%s",
                job.get("panel_name"),
                uname,
                (last_err or "")[:160],
            )
        else:
            async with lock:
                fail_n += 1
            bump_job(job_id, ok=False)
            logger.warning(
                "purge-user fail panel=%s user=%s names=%s err=%s",
                job.get("panel_name"),
                uname,
                names[:5],
                (last_err or "")[:200],
            )

    await asyncio.gather(*[_one(j) for j in work], return_exceptions=True)
    finish_job_id(
        job_id,
        ok=ok_n + skip_n,
        failed=fail_n,
        message=(
            f"حذف ریموت {uname} — موفق {ok_n}"
            + (f" · رد {skip_n}" if skip_n else "")
            + (f" · ناموفق {fail_n}" if fail_n else "")
        ),
    )
    logger.info(
        "purge-user done user=%s n=%s ok=%s skip=%s fail=%s dt=%.2fs",
        uname,
        len(work),
        ok_n,
        skip_n,
        fail_n,
        time.monotonic() - t0,
    )


async def sync_delete_user(db: AsyncSession, user: User) -> list[dict]:
    """Legacy sync path — prefer snapshot + purge_user_remotes_background.

    Still used only if a caller needs in-request outcomes. Keeps a short
    budget and never blocks Astra delete on remote failures.
    """
    jobs = await snapshot_user_delete_jobs(db, user)
    # Mark local accounts deleted before caller removes the user row.
    result = await db.execute(
        select(PanelAccount).where(PanelAccount.user_id == user.id)
    )
    for acc in result.scalars().all():
        acc.status = PanelAccountStatus.deleted
        acc.error_message = None
        try:
            acc.links = []
        except Exception:  # noqa: BLE001
            pass
    await db.flush()
    return [
        {
            "panel_id": j.get("panel_id"),
            "panel_name": j.get("panel_name"),
            "ok": True,
            "skipped": not bool(j.get("panel_active")),
            "error": None
            if j.get("panel_active")
            else "پنل خاموش — در پس‌زمینه تلاش می‌شود",
        }
        for j in jobs
    ]


async def _delete_panel_accounts_remote(
    db: AsyncSession,
    user: User,
    accounts: list[PanelAccount],
    *,
    clear_links_always: bool = True,
    fast: bool = False,
    concurrency: int | None = None,
) -> list[dict]:
    """Cut remotes for these accounts and mark them deleted locally.

    Share links are wiped first so the sub drops configs immediately.
    ``fast=True``: parallel delete with a short-but-real budget (~8s, 2 tries)
    then disable fallback; local row is always marked deleted so quota stays
    (``used_traffic`` never reset) and heal cannot recreate the tunnel.

    ``concurrency`` overrides the global remote semaphore for group-apply waves
    so delete/add can run many users × panels at once.
    """
    if not accounts:
        return []

    # Sub feed first — never wait on remote HTTP to hide configs
    if clear_links_always:
        for a in accounts:
            a.links = []
            a.links_by_group = {}
        await db.flush()

    if concurrency is not None:
        sem = asyncio.Semaphore(max(1, min(int(concurrency), 96)))
    else:
        sem = _remote_sem()
    t0 = time.monotonic()
    # 1.15s was too aggressive — Marzban/PasarGuard/Astra rebuild often need
    # several seconds; failed deletes left ghosts on the main panel while the
    # sub already looked empty.
    timeout = 6.0 if fast else 20.0
    attempts = 2 if fast else 3

    async def _disable(account: PanelAccount, panel: Panel, uname: str) -> bool:
        adapter = get_adapter(panel)
        try:
            payload = UserPayload(
                username=uname,
                status="disabled",
                data_limit=1,
                expire=1,
                uuid=account.uuid,
                config={
                    "_remote_id": (account.remote_id or "").strip(),
                    "_astra_skip_nginx": True,
                },
            )
            async with sem:
                res = await asyncio.wait_for(
                    adapter.modify_user(payload), timeout=timeout
                )
            return bool(res and res.success)
        except Exception:  # noqa: BLE001
            return False
        finally:
            try:
                await adapter.close()  # type: ignore[attr-defined]
            except Exception:
                pass

    async def _remote(account: PanelAccount) -> dict:
        panel = account.panel
        name = panel.name if panel else f"#{account.panel_id}"
        uname = (account.remote_username or user.username or "").strip()
        base = {
            "panel_id": account.panel_id,
            "panel_name": name,
            "account_id": account.id,
            "group_id": int(account.group_id) if account.group_id is not None else None,
        }

        if not panel:
            return {**base, "ok": False, "error": "پنل پیدا نشد — حذف لغو شد"}
        if not uname:
            return {**base, "ok": False, "error": "یوزرنیم ریموت خالی است"}

        last_err = "حذف از پنل ناموفق بود"
        for attempt in range(attempts):
            adapter = get_adapter(panel)
            try:
                async with sem:
                    res = await asyncio.wait_for(
                        adapter.delete_user(
                            uname, account.remote_id or account.remote_username
                        ),
                        timeout=timeout,
                    )
            except Exception as e:  # noqa: BLE001
                last_err = _exc_msg(e)
                res = None
            finally:
                try:
                    await adapter.close()  # type: ignore[attr-defined]
                except Exception:
                    pass

            if res is not None and (res.success or _is_not_found_err(res.error)):
                return {**base, "ok": True, "error": None}
            if res is not None:
                last_err = res.error or last_err
            if attempt + 1 < attempts:
                await asyncio.sleep(0.2)

        if await _disable(account, panel, uname):
            return {**base, "ok": True, "error": None}
        return {**base, "ok": False, "error": last_err}

    outcomes = list(await asyncio.gather(*[_remote(a) for a in accounts]))

    # Preserve raw meters across remote delete — never refund on remove-from-group.
    raw_floor = {int(a.id): max(0, int(a.used_traffic or 0)) for a in accounts}
    before_used = int(user.used_traffic or 0)

    by_id = {a.id: a for a in accounts}
    for row in outcomes:
        account = by_id.get(row.get("account_id"))
        if account is None:
            continue
        # Always retire locally — used_traffic kept for Astra quota
        account.links = []
        account.links_by_group = {}
        account.status = PanelAccountStatus.deleted
        account.error_message = None if row.get("ok") else (
            row.get("error") or "قطع ریموت ناموفق"
        )
        floor = raw_floor.get(int(account.id), 0)
        if floor > int(account.used_traffic or 0):
            account.used_traffic = floor

    await db.flush()
    # Bank deleted meters into user.used_traffic immediately (monotonic).
    # Without this, a later recount that misses deleted rows refunds volume.
    try:
        await recount_user_used_traffic(db, user)
    except Exception:  # noqa: BLE001
        logger.warning(
            "post-delete recount failed user=%s", user.username, exc_info=True
        )
    if int(user.used_traffic or 0) < before_used:
        user.used_traffic = before_used
    logger.info(
        "delete-panel-accounts user=%s panels=%s ok=%s total=%.2fs",
        user.username,
        len(accounts),
        sum(1 for r in outcomes if r.get("ok")),
        time.monotonic() - t0,
    )
    return outcomes


async def deprovision_all_accounts_on_panel(db: AsyncSession, panel_id: int) -> dict:
    """Delete every remote account on this panel, then mark local rows deleted.

    Used before removing a panel from Astra so remotes are not left with live configs.
    Covers Marzban / Sanaei / PasarGuard / Rebecca / Astra node — works even when
    the Astra panel row is already inactive.

    Critical: clear links + mark deleted + COMMIT before remote HTTP so other
    sessions (subscription feed) stop emitting configs immediately. Invalidate
    alone without commit left the old feed in place for the whole remote-delete
    wave (often minutes).
    """
    pid = int(panel_id)
    result = await db.execute(
        select(PanelAccount)
        .where(
            PanelAccount.panel_id == pid,
            PanelAccount.status != PanelAccountStatus.deleted,
        )
        .options(
            selectinload(PanelAccount.panel),
            selectinload(PanelAccount.user),
        )
    )
    accounts = list(result.scalars().unique().all())
    if not accounts:
        return {"accounts": 0, "ok": 0, "fail": 0}

    # Snapshot remotes before expire-on-commit; cut local feed first.
    remote_jobs: list[dict] = []
    touched_uids: list[int] = []
    seen_u: set[int] = set()
    by_user: dict[int, list[PanelAccount]] = {}
    users: dict[int, User] = {}
    for a in accounts:
        a.links = []
        a.links_by_group = {}
        a.status = PanelAccountStatus.deleted
        a.error_message = None
        uid = int(a.user_id)
        if uid not in seen_u:
            seen_u.add(uid)
            touched_uids.append(uid)
        by_user.setdefault(uid, []).append(a)
        if a.user is not None:
            users[uid] = a.user
        panel = a.panel
        uname = (a.remote_username or "").strip()
        if panel is not None and uname:
            remote_jobs.append(
                {
                    "panel": panel,
                    "uname": uname,
                    "remote_id": (a.remote_id or "").strip() or None,
                    "uuid": a.uuid,
                    "user_id": uid,
                    "account_id": int(a.id),
                }
            )

    await db.flush()
    try:
        await db.commit()
    except Exception:  # noqa: BLE001
        logger.exception("deprovision early commit failed panel=%s", pid)
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass
        raise

    try:
        from app.api.subscription import invalidate_user_feed_cache

        if touched_uids:
            invalidate_user_feed_cache(*touched_uids)
    except Exception:  # noqa: BLE001
        pass

    ok = 0
    fail = 0
    # Parallel remote cut — local rows already deleted so sub stays clean.
    if remote_jobs:
        sem = asyncio.Semaphore(min(48, max(8, len(remote_jobs))))

        async def _cut_one(job: dict) -> bool:
            panel = job["panel"]
            uname = job["uname"]
            adapter = get_adapter(panel)
            try:
                async with sem:
                    res = await asyncio.wait_for(
                        adapter.delete_user(uname, job.get("remote_id") or uname),
                        timeout=8.0,
                    )
                if res is not None and (res.success or _is_not_found_err(res.error)):
                    return True
                # Disable fallback so ghosts stop emitting traffic
                payload = UserPayload(
                    username=uname,
                    status="disabled",
                    data_limit=1,
                    expire=1,
                    uuid=job.get("uuid"),
                    config={
                        "_remote_id": job.get("remote_id") or "",
                        "_astra_skip_nginx": True,
                    },
                )
                async with sem:
                    res2 = await asyncio.wait_for(
                        adapter.modify_user(payload), timeout=6.0
                    )
                return bool(res2 and res2.success)
            except Exception:  # noqa: BLE001
                return False
            finally:
                try:
                    await adapter.close()  # type: ignore[attr-defined]
                except Exception:
                    pass

        results = await asyncio.gather(
            *[_cut_one(j) for j in remote_jobs], return_exceptions=True
        )
        for r in results:
            if r is True:
                ok += 1
            else:
                fail += 1

    for uid in touched_uids:
        user = users.get(uid)
        if user is None:
            try:
                user = await db.get(User, uid)
            except Exception:  # noqa: BLE001
                user = None
        if user is None:
            continue
        try:
            await recount_user_used_traffic(db, user)
        except Exception:  # noqa: BLE001
            logger.warning(
                "deprovision-panel recount failed user_id=%s", uid, exc_info=True
            )
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass

    try:
        await db.commit()
    except Exception:  # noqa: BLE001
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass

    try:
        from app.api.subscription import invalidate_user_feed_cache

        if touched_uids:
            invalidate_user_feed_cache(*touched_uids)
    except Exception:  # noqa: BLE001
        pass
    logger.info(
        "deprovision-panel panel=%s accounts=%s ok=%s fail=%s",
        pid,
        len(accounts),
        ok,
        fail,
    )
    return {"accounts": len(accounts), "ok": ok, "fail": fail}


async def clear_group_panel_share_links(
    db: AsyncSession, group_id: int, panel_ids: list[int]
) -> list[int]:
    """Wipe share links for accounts of removed group×panel pairs (sub drops now)."""
    pids = sorted({int(p) for p in panel_ids if p is not None})
    if not pids:
        return []
    result = await db.execute(
        select(PanelAccount).where(
            PanelAccount.group_id == int(group_id),
            PanelAccount.panel_id.in_(pids),
            PanelAccount.status != PanelAccountStatus.deleted,
        )
    )
    rows = list(result.scalars().all())
    touched: list[int] = []
    seen: set[int] = set()
    for a in rows:
        a.links = []
        a.links_by_group = {}
        uid = int(a.user_id)
        if uid not in seen:
            seen.add(uid)
            touched.append(uid)
    if rows:
        await db.flush()
        logger.info(
            "clear group-panel share-links group=%s panels=%s accounts=%s",
            group_id,
            pids,
            len(rows),
        )
    return touched


async def sync_delete_user_group_accounts(
    db: AsyncSession,
    user: User,
    group_ids: list[int],
    *,
    fast: bool = True,
) -> list[dict]:
    """
    Delete remote accounts that belong to the given Astra groups, then mark
    those PanelAccount rows deleted.

    ``used_traffic`` on retired rows is never cleared — quota stays banked.

    Used when an admin removes groups from a user / category. Also catches
    legacy rows with ``group_id=NULL`` whose panel belongs only to the
    removed groups (not claimed by the user's remaining membership).
    """
    from app.models.group import GroupPanel

    want = {int(g) for g in group_ids if g is not None}
    if not want:
        return []

    result = await db.execute(
        select(PanelAccount)
        .where(PanelAccount.user_id == user.id)
        .options(selectinload(PanelAccount.panel))
    )
    all_acc = list(result.scalars().all())
    accounts = [
        a
        for a in all_acc
        if a.status != PanelAccountStatus.deleted
        and getattr(a, "group_id", None) is not None
        and int(a.group_id) in want
    ]
    seen = {int(a.id) for a in accounts}

    # Legacy / orphan: null group_id on a panel that only the removed groups claim
    ug = await db.execute(
        select(UserGroup.group_id).where(UserGroup.user_id == int(user.id))
    )
    remaining = {
        int(r[0])
        for r in ug.all()
        if r[0] is not None and int(r[0]) not in want
    }
    removed_panel_ids: set[int] = set()
    keep_panel_ids: set[int] = set()
    gp = await db.execute(
        select(GroupPanel.group_id, GroupPanel.panel_id).where(
            GroupPanel.group_id.in_(sorted(want | remaining) or [-1])
        )
    )
    for gid, pid in gp.all():
        if gid is None or pid is None:
            continue
        if int(gid) in want:
            removed_panel_ids.add(int(pid))
        if int(gid) in remaining:
            keep_panel_ids.add(int(pid))
    orphan_panels = removed_panel_ids - keep_panel_ids
    if orphan_panels:
        for a in all_acc:
            if int(a.id) in seen:
                continue
            if a.status == PanelAccountStatus.deleted:
                continue
            if getattr(a, "group_id", None) is not None:
                continue
            if int(a.panel_id) in orphan_panels:
                accounts.append(a)
                seen.add(int(a.id))

    return await _delete_panel_accounts_remote(
        db, user, accounts, fast=bool(fast)
    )


async def sync_delete_user_group_panel_accounts(
    db: AsyncSession,
    user: User,
    group_id: int,
    panel_ids: list[int],
) -> list[dict]:
    """
    Delete remotes for specific (panel × group) accounts.

    Used when an admin removes panels from a sales group — configs must leave
    both the subscription feed and the upstream panel, not merely hide in sub.
    """
    want_panels = {int(p) for p in panel_ids if p is not None}
    gid = int(group_id)
    if not want_panels:
        return []

    result = await db.execute(
        select(PanelAccount)
        .where(PanelAccount.user_id == user.id)
        .options(selectinload(PanelAccount.panel))
    )
    all_acc = list(result.scalars().all())
    accounts = [
        a
        for a in all_acc
        if a.status != PanelAccountStatus.deleted
        and int(a.panel_id) in want_panels
        and getattr(a, "group_id", None) is not None
        and int(a.group_id) == gid
    ]
    seen = {int(a.id) for a in accounts}
    # Legacy null-group rows on those panels when no other group still claims them
    ug = await db.execute(
        select(UserGroup.group_id).where(UserGroup.user_id == int(user.id))
    )
    other_gids = [
        int(r[0]) for r in ug.all() if r[0] is not None and int(r[0]) != gid
    ]
    keep_panels: set[int] = set()
    if other_gids:
        kp = await db.execute(
            select(GroupPanel.panel_id).where(GroupPanel.group_id.in_(other_gids))
        )
        keep_panels = {int(p) for (p,) in kp.all() if p is not None}
    for a in all_acc:
        if int(a.id) in seen:
            continue
        if a.status == PanelAccountStatus.deleted:
            continue
        if int(a.panel_id) not in want_panels:
            continue
        if getattr(a, "group_id", None) is not None:
            continue
        if int(a.panel_id) in keep_panels:
            continue
        accounts.append(a)
        seen.add(int(a.id))
    return await _delete_panel_accounts_remote(db, user, accounts, fast=True)


def _account_needs_remote_provision(account: PanelAccount | None) -> bool:
    """True when apply/heal must create or repair this (panel × group) row.

    Healthy active remotes are left alone so «اعمال پنل‌ها روی ساب» after adding
    one panel does not re-touch every working account (timeouts / false errors).

    Active rows with no remote identity / no share links still need work — that
    is the usual «پنل اضافه شد ولی روی ساب نیامد» case after a failed apply.
    """
    if account is None:
        return True
    st = account.status
    if st in (
        PanelAccountStatus.pending,
        PanelAccountStatus.error,
        PanelAccountStatus.deleted,
    ):
        return True
    if st == PanelAccountStatus.active:
        has_remote = bool((account.remote_username or "").strip() or (account.uuid or "").strip())
        has_links = bool(account.links) if isinstance(account.links, list) else False
        if not has_remote or not has_links:
            # Skip intentional quota freezes that keep remote id but empty links
            err = (account.error_message or "").strip()
            if err.startswith("ASTRA_QUOTA_FROZEN") and has_remote:
                return False
            return True
    return False


def _filter_provision_gaps(
    user: User,
    targets: list[tuple[Panel, dict, int]],
    *,
    only_group_id: int | None = None,
) -> list[tuple[Panel, dict, int]]:
    """Keep only targets that still need a remote create/repair for this user."""
    by_key: dict[tuple[int, int], PanelAccount] = {}
    for a in list(getattr(user, "panel_accounts", None) or []):
        try:
            pid = int(a.panel_id)
            agid = int(getattr(a, "group_id", None) or 0)
        except (TypeError, ValueError):
            continue
        prev = by_key.get((pid, agid))
        # Prefer a non-deleted row when duplicates somehow exist
        if prev is None or (
            prev.status == PanelAccountStatus.deleted
            and a.status != PanelAccountStatus.deleted
        ):
            by_key[(pid, agid)] = a

    out: list[tuple[Panel, dict, int]] = []
    for panel, cfg, gid in targets:
        g = int(gid or 0)
        if only_group_id is not None and g != int(only_group_id):
            continue
        acc = by_key.get((int(panel.id), g))
        if _account_needs_remote_provision(acc):
            out.append((panel, dict(cfg or {}), g))
    return out


async def retry_failed_accounts(
    db: AsyncSession,
    user: User,
    *,
    group_id: int | None = None,
    overall_timeout: float = 35.0,
) -> list[PanelAccount]:
    """Retry error/pending on live panels; drop rows for off/missing panels.

    A disabled panel must not keep showing as a user error — those local rows
    are marked deleted (no remote call; panel is already unreachable/off).

    ``group_id`` limits retry to that sales group's accounts (group apply path).
    """
    cond = [
        PanelAccount.user_id == user.id,
        PanelAccount.status.in_(
            (PanelAccountStatus.error, PanelAccountStatus.pending)
        ),
    ]
    if group_id is not None:
        cond.append(PanelAccount.group_id == int(group_id))
    result = await db.execute(
        select(PanelAccount)
        .where(*cond)
        .options(selectinload(PanelAccount.panel))
    )
    failed = list(result.scalars().all())
    if not failed:
        return []

    ug = await db.execute(select(UserGroup.group_id).where(UserGroup.user_id == user.id))
    group_ids = [row[0] for row in ug.all()]
    claim_cfg: dict[tuple[int, int], dict] = {}
    if group_ids:
        for panel, cfg, gid in await resolve_panels_for_groups(db, group_ids):
            claim_cfg[(int(panel.id), int(gid))] = dict(cfg or {})

    panels: list[tuple[Panel, dict, int]] = []
    dropped = 0
    for a in failed:
        panel = a.panel
        if panel is None or not bool(getattr(panel, "is_active", True)):
            a.status = PanelAccountStatus.deleted
            a.error_message = None
            a.links = []
            a.links_by_group = {}
            dropped += 1
            continue
        gid = int(getattr(a, "group_id", 0) or 0)
        if group_id is not None and gid != int(group_id):
            continue
        cfg = claim_cfg.get((int(a.panel_id), gid)) or next(
            (c for (pid, _g), c in claim_cfg.items() if pid == a.panel_id),
            {},
        )
        panels.append((panel, dict(cfg), gid))

    if dropped:
        await db.flush()
        logger.info(
            "retry drop inactive-panel errors user=%s dropped=%s",
            user.username,
            dropped,
        )

    if not panels:
        return []
    budget = max(20.0, float(overall_timeout or 35.0))
    return await provision_user_on_panels(
        db, user, panels, fast=True, overall_timeout=budget
    )


def _empty_retry_all_stats() -> dict:
    return {
        "attempted": 0,
        "recovered": 0,
        "remaining": 0,
        "dropped": 0,
        "skipped_unreachable": 0,
        "skipped_capacity": 0,
        "panels_ok": [],
        "panels_down": [],
        "panels_down_detail": [],
        "users_recovered": 0,
        "users_remaining": 0,
        "swept_active": 0,
        "swept_pending": 0,
        "swept_inactive": 0,
    }


async def sweep_stale_panel_errors(db: AsyncSession) -> dict[str, int]:
    """Instant local cleanup — no remote HTTP.

    Clears inflated «خطا» counts that are not real actionable failures:
    - error rows that already have share links → active
    - timeout / unreachable / db-busy noise (not auth) → pending for heal
    - error/pending on inactive panels → deleted (off/removed must not linger)
    """
    from sqlalchemy import text

    from app.core.database import _IS_SQLITE

    swept_active = 0
    swept_pending = 0
    swept_inactive = 0

    # 0) Off panels must not keep sticky errors in the Users banner
    if not _IS_SQLITE:
        r0 = await db.execute(
            text(
                """
                UPDATE panel_accounts AS pa
                SET status = 'deleted',
                    error_message = NULL,
                    links = '[]'::jsonb,
                    links_by_group = '{}'::jsonb
                FROM panels AS p
                WHERE pa.panel_id = p.id
                  AND p.is_active IS NOT TRUE
                  AND pa.status IN ('error', 'pending')
                """
            )
        )
        swept_inactive = int(r0.rowcount or 0)
    else:
        result = await db.execute(
            select(PanelAccount)
            .join(Panel, Panel.id == PanelAccount.panel_id)
            .where(
                PanelAccount.status.in_(
                    (PanelAccountStatus.error, PanelAccountStatus.pending)
                ),
                Panel.is_active.is_(False),
            )
            .limit(8000)
        )
        for acc in result.scalars().all():
            acc.status = PanelAccountStatus.deleted
            acc.error_message = None
            acc.links = []
            acc.links_by_group = {}
            swept_inactive += 1

    # 1) Sticky errors that already have configs
    if not _IS_SQLITE:
        r1 = await db.execute(
            text(
                """
                UPDATE panel_accounts AS pa
                SET status = 'active', error_message = NULL
                FROM panels AS p
                WHERE pa.panel_id = p.id
                  AND p.is_active IS TRUE
                  AND pa.status = 'error'
                  AND pa.links IS NOT NULL
                  AND jsonb_typeof(pa.links::jsonb) = 'array'
                  AND jsonb_array_length(pa.links::jsonb) > 0
                """
            )
        )
        swept_active = int(r1.rowcount or 0)
    else:
        # SQLite / other: ORM batch
        result = await db.execute(
            select(PanelAccount)
            .join(Panel, Panel.id == PanelAccount.panel_id)
            .where(
                PanelAccount.status == PanelAccountStatus.error,
                Panel.is_active.is_(True),
            )
            .limit(5000)
        )
        for acc in result.scalars().all():
            if acc.links:
                acc.status = PanelAccountStatus.active
                acc.error_message = None
                swept_active += 1

    # 2) Soft/transient failures → pending (heal will rebuild)
    if not _IS_SQLITE:
        r2 = await db.execute(
            text(
                """
                UPDATE panel_accounts AS pa
                SET status = 'pending', error_message = NULL
                FROM panels AS p
                WHERE pa.panel_id = p.id
                  AND p.is_active IS TRUE
                  AND pa.status = 'error'
                  AND COALESCE(pa.error_message, '') <> ''
                  AND (
                        pa.error_message ILIKE '%timeout%'
                     OR pa.error_message ILIKE '%timed out%'
                     OR pa.error_message ILIKE '%طول کشید%'
                     OR pa.error_message ILIKE '%تایم%'
                     OR pa.error_message ILIKE '%در دسترس نیست%'
                     OR pa.error_message ILIKE '%ارتباط با پنل%'
                     OR pa.error_message ILIKE '%connection is closed%'
                     OR pa.error_message ILIKE '%PendingRollback%'
                     OR pa.error_message ILIKE '%شلوغ%'
                     OR pa.error_message ILIKE '%waiting for panel response%'
                     OR pa.error_message ILIKE '%Group not found%'
                     OR pa.error_message ILIKE '%هنوز ساخته نشده%'
                     OR pa.error_message ILIKE '%کاربر روی این پنل وجود ندارد%'
                     OR pa.error_message ILIKE '%too many clients%'
                     OR pa.error_message ILIKE '%sorry, too many clients%'
                     OR pa.error_message ILIKE '%Too many open files%'
                     OR pa.error_message ILIKE '%queuepool%'
                     OR pa.error_message ILIKE '%remaining connection slots%'
                     OR pa.error_message ILIKE '%greenlet_spawn%'
                     OR pa.error_message ILIKE '%await_only%'
                     OR pa.error_message ILIKE '%MissingGreenlet%'
                     OR pa.error_message ILIKE '%DetachedInstance%'
                     OR pa.error_message ILIKE '%not bound to a Session%'
                     OR pa.error_message ILIKE '%خطای داخلی همگام%'
                     OR pa.error_message ILIKE '%sanaei request failed%'
                  )
                  AND pa.error_message NOT ILIKE '%401%'
                  AND pa.error_message NOT ILIKE '%unauthorized%'
                  AND pa.error_message NOT ILIKE '%رمز عبور%'
                  AND pa.error_message NOT ILIKE '%نام کاربری یا رمز%'
                  AND pa.error_message NOT ILIKE '%user limit reached%'
                  AND pa.error_message NOT ILIKE '%limit reached%'
                  AND pa.error_message NOT ILIKE '%ظرفیت%'
                """
            )
        )
        swept_pending = int(r2.rowcount or 0)
    else:
        result = await db.execute(
            select(PanelAccount)
            .join(Panel, Panel.id == PanelAccount.panel_id)
            .where(
                PanelAccount.status == PanelAccountStatus.error,
                Panel.is_active.is_(True),
            )
            .limit(5000)
        )
        for acc in result.scalars().all():
            msg = acc.error_message or ""
            if _is_auth_err(msg) or _is_capacity_err(msg):
                continue
            if _is_timeout_err(msg) or _is_unreachable_err(msg) or (
                "شلوغ" in msg or "PendingRollback" in msg or "connection is closed" in msg
            ):
                acc.status = PanelAccountStatus.pending
                acc.error_message = None
                swept_pending += 1

    if swept_active or swept_pending or swept_inactive:
        try:
            await db.commit()
        except Exception:  # noqa: BLE001
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
            return {
                "swept_active": 0,
                "swept_pending": 0,
                "swept_inactive": 0,
            }
        logger.info(
            "sweep_stale_panel_errors active=%s pending=%s inactive=%s",
            swept_active,
            swept_pending,
            swept_inactive,
        )
    return {
        "swept_active": swept_active,
        "swept_pending": swept_pending,
        "swept_inactive": swept_inactive,
    }


async def retry_all_failed_accounts(
    db: AsyncSession,
    *,
    overall_timeout: float = 180.0,
    per_remote_timeout: float = 22.0,
    probe_timeout: float = 12.0,
    concurrency: int = 20,
    limit_accounts: int | None = None,
    account_ids: list[int] | None = None,
) -> dict:
    """Retry every error/pending account across live panels.

    Probe is soft: only hard-down panels are skipped. Timeouts/cancels verify
    with ``get_usage`` so already-provisioned remotes clear sticky false errors.
    """
    async with _bulk_retry_lock:
        sweep = {} if account_ids is not None else await sweep_stale_panel_errors(db)
        stats = await _retry_all_failed_accounts_inner(
            db,
            overall_timeout=overall_timeout,
            per_remote_timeout=per_remote_timeout,
            probe_timeout=probe_timeout,
            concurrency=concurrency,
            limit_accounts=limit_accounts, account_ids=account_ids,
        )
        stats["swept_active"] = int(sweep.get("swept_active") or 0)
        stats["swept_pending"] = int(sweep.get("swept_pending") or 0)
        stats["swept_inactive"] = int(sweep.get("swept_inactive") or 0)
        return stats


async def _probe_panel_alive(panel: Panel, timeout: float) -> tuple[str, str]:
    """Return (state, err) where state is ``ok`` | ``soft`` | ``down``."""
    adapter = get_adapter(panel)
    try:
        result = await asyncio.wait_for(adapter.test_connection(), timeout=timeout)
        if result.success:
            return "ok", ""
        err = (result.error or "probe failed").strip() or "probe failed"
        if _is_hard_down_err(err):
            return "down", err
        # Ambiguous failure (timeout/ssl/5xx) — still try account ops
        return "soft", err
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        err = _exc_msg(exc) or "Timeout waiting for panel response"
        if _is_hard_down_err(err):
            return "down", err
        return "soft", err
    finally:
        try:
            await adapter.close()  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass


async def _retry_all_failed_accounts_inner(
    db: AsyncSession,
    *,
    overall_timeout: float,
    per_remote_timeout: float,
    probe_timeout: float,
    concurrency: int,
    limit_accounts: int | None,
    account_ids: list[int] | None = None,
) -> dict:
    t0 = time.monotonic()
    stats = _empty_retry_all_stats()
    # Never ORM-load the whole 50k pending backlog — that held the DB session
    # open through remote I/O and aborted with «connection is closed».
    lim = int(limit_accounts) if limit_accounts and int(limit_accounts) > 0 else 1200
    lim = max(40, min(lim, 2500))
    candidate_cap = min(8000, max(lim * 4, lim))
    prio = case(
        (PanelAccount.status == PanelAccountStatus.error, 0),
        (
            and_(
                PanelAccount.status == PanelAccountStatus.pending,
                func.coalesce(PanelAccount.error_message, "") != "",
            ),
            1,
        ),
        else_=2,
    )
    id_rows = (
        await db.execute(
            select(PanelAccount.id)
            .join(Panel, Panel.id == PanelAccount.panel_id)
            .join(User, User.id == PanelAccount.user_id)
            .where(
                PanelAccount.id.in_(account_ids) if account_ids is not None else True,
                PanelAccount.status == PanelAccountStatus.error if account_ids is not None else PanelAccount.status.in_(
                    (PanelAccountStatus.error, PanelAccountStatus.pending)
                ),
                Panel.is_active.is_(True),
                User.status == UserStatus.active,
            )
            .order_by(prio.asc(), PanelAccount.id.asc())
            .limit(candidate_cap)
        )
    ).all()
    cand_ids = [int(r[0]) for r in id_rows if r and r[0]]
    if not cand_ids:
        return stats
    result = await db.execute(
        select(PanelAccount)
        .where(PanelAccount.id.in_(cand_ids))
        .options(
            selectinload(PanelAccount.panel),
            selectinload(PanelAccount.user),
        )
        .order_by(PanelAccount.id.asc())
    )
    failed = list(result.scalars().all())
    if not failed:
        return stats
    start_error_users = {int(a.user_id) for a in failed}
    logger.info(
        "retry-all candidates=%s lim=%s (error-first; skip empty-pending flood)",
        len(failed),
        lim,
    )

    live: list[PanelAccount] = []
    dropped = 0
    skipped_capacity = 0
    for a in failed:
        panel = a.panel
        if panel is None or not bool(getattr(panel, "is_active", True)):
            a.status = PanelAccountStatus.deleted
            a.error_message = None
            a.links = []
            a.links_by_group = {}
            dropped += 1
            continue
        # Capacity-full: panel is up; hammering create wastes time and keeps
        # the banner scary. Leave the row (for user detail) but don't retry.
        if a.status == PanelAccountStatus.error and _is_capacity_err(
            a.error_message
        ):
            skipped_capacity += 1
            continue
        live.append(a)
    stats["dropped"] = dropped
    stats["skipped_capacity"] = skipped_capacity
    if dropped:
        await db.flush()
        try:
            await db.commit()
        except Exception:  # noqa: BLE001
            pass
        logger.info("retry-all drop inactive-panel errors dropped=%s", dropped)
    if skipped_capacity:
        logger.info(
            "retry-all skip capacity-full accounts count=%s", skipped_capacity
        )

    if not live:
        still_error_rows = [
            a
            for a in failed
            if a.status == PanelAccountStatus.error
            and not _is_capacity_err(a.error_message)
        ]
        end_error_users = {int(a.user_id) for a in still_error_rows}
        stats["users_recovered"] = len(start_error_users - end_error_users)
        stats["remaining"] = len(still_error_rows)
        stats["users_remaining"] = len(end_error_users)
        return stats

    panels_by_id: dict[int, Panel] = {}
    for a in live:
        if a.panel is not None:
            panels_by_id[int(a.panel_id)] = a.panel

    probe_tasks = {
        pid: asyncio.create_task(_probe_panel_alive(panel, probe_timeout))
        for pid, panel in panels_by_id.items()
    }
    probe_state: dict[int, str] = {}
    probe_err: dict[int, str] = {}
    if probe_tasks:
        _done, probe_pending = await asyncio.wait(
            probe_tasks.values(), timeout=float(probe_timeout) + 3.0
        )
        for t in probe_pending:
            t.cancel()
        if probe_pending:
            await asyncio.gather(*probe_pending, return_exceptions=True)
        for pid, task in probe_tasks.items():
            if task in probe_pending or task.cancelled():
                # Timed out probe → soft (still attempt accounts)
                probe_state[pid] = "soft"
                probe_err[pid] = "Timeout waiting for panel response"
                continue
            try:
                state, err = task.result()
                probe_state[pid] = (
                    state if state in ("ok", "soft", "down") else "soft"
                )
                probe_err[pid] = (err or "").strip()
            except Exception as exc:  # noqa: BLE001
                probe_state[pid] = "soft"
                probe_err[pid] = _exc_msg(exc) or "probe failed"

    panels_ok_names: list[str] = []
    panels_down_names: list[str] = []
    panels_down_detail: list[dict[str, str]] = []
    ok_accounts: list[PanelAccount] = []
    soft_accounts: list[PanelAccount] = []
    down_accounts: list[PanelAccount] = []
    skipped = 0
    down_seen: set[int] = set()
    for a in live:
        pid = int(a.panel_id)
        name = (a.panel.name if a.panel else None) or f"#{pid}"
        state = probe_state.get(pid, "soft")
        if state == "down":
            down_accounts.append(a)
            skipped += 1
            if pid not in down_seen:
                down_seen.add(pid)
                panels_down_names.append(name)
                panels_down_detail.append(
                    {
                        "name": name,
                        "reason": _short_panel_down_reason(probe_err.get(pid)),
                        "detail": (probe_err.get(pid) or "")[:160],
                    }
                )
            continue
        if state == "ok":
            ok_accounts.append(a)
            if name not in panels_ok_names:
                panels_ok_names.append(name)
        else:
            soft_accounts.append(a)
            if name not in panels_ok_names:
                panels_ok_names.append(name)

    # Stamp clear reasons on broken panels (auth / hard-down) — no wasted retries.
    # Flush only (no mid-transaction commit) so ORM rows stay usable until the
    # final commit at the end of this retry pass.
    stamped = 0
    for a in down_accounts:
        panel = a.panel
        err = probe_err.get(int(a.panel_id), "") or "پنل در دسترس نیست"
        a.status = PanelAccountStatus.error
        a.error_message = _format_remote_error(
            panel,
            action="بررسی اتصال پنل",
            err=err,
            username=(a.remote_username or None),
        )
        stamped += 1
    if stamped:
        try:
            await db.flush()
        except Exception:  # noqa: BLE001
            logger.debug("retry-all stamp down errors flush failed", exc_info=True)
        logger.info(
            "retry-all stamped down-panel errors count=%s panels=%s",
            stamped,
            ",".join(panels_down_names) or "-",
        )

    def _fair_round_robin(rows: list[PanelAccount]) -> list[PanelAccount]:
        """Don't let one fat panel starve recoveries on other healthy panels."""
        from collections import defaultdict, deque

        buckets: dict[int, deque[PanelAccount]] = defaultdict(deque)
        for row in rows:
            buckets[int(row.panel_id)].append(row)
        out: list[PanelAccount] = []
        while buckets:
            for pid in list(buckets.keys()):
                q = buckets[pid]
                if q:
                    out.append(q.popleft())
                if not q:
                    del buckets[pid]
        return out

    # Sticky «Timeout / قطع» on panels that just probed OK/soft are false alarms —
    # requeue as pending so heal actually retries instead of leaving scary text.
    requeued = 0
    for a in ok_accounts + soft_accounts:
        if a.status != PanelAccountStatus.error:
            continue
        msg = a.error_message or ""
        if _is_timeout_err(msg) or (
            _is_unreachable_err(msg) and not _is_auth_err(msg)
        ):
            a.status = PanelAccountStatus.pending
            a.error_message = None
            requeued += 1
    if requeued:
        try:
            await db.flush()
        except Exception:  # noqa: BLE001
            pass
        logger.info(
            "retry-all requeued false timeout/unreachable errors count=%s",
            requeued,
        )

    # Healthy first, then soft — fair across panels; limit AFTER probe so a
    # broken fat panel (wrong password) cannot eat the whole batch.
    reachable = _fair_round_robin(ok_accounts) + _fair_round_robin(soft_accounts)
    reachable = reachable[:lim]

    stats["skipped_unreachable"] = skipped
    stats["panels_ok"] = panels_ok_names
    stats["panels_down"] = panels_down_names
    stats["panels_down_detail"] = panels_down_detail
    stats["skipped_unreachable"] = skipped
    stats["attempted"] = len(reachable)

    if not reachable:
        still_error_rows = [
            a
            for a in failed
            if a.status == PanelAccountStatus.error
            and not _is_capacity_err(a.error_message)
        ]
        end_error_users = {int(a.user_id) for a in still_error_rows}
        stats["remaining"] = len(still_error_rows)
        stats["users_remaining"] = len(end_error_users)
        stats["users_recovered"] = len(start_error_users - end_error_users)
        logger.info(
            "retry-all skip all hard-down accounts=%s panels=%s dt=%.2fs",
            skipped,
            ",".join(panels_down_names) or "-",
            time.monotonic() - t0,
        )
        return stats

    user_ids = {int(a.user_id) for a in reachable}
    ug = await db.execute(
        select(UserGroup.user_id, UserGroup.group_id).where(
            UserGroup.user_id.in_(user_ids or [-1])
        )
    )
    user_gids: dict[int, set[int]] = {}
    all_gids: set[int] = set()
    for uid, gid in ug.all():
        user_gids.setdefault(int(uid), set()).add(int(gid))
        all_gids.add(int(gid))

    claim_cfg: dict[tuple[int, int], dict] = {}
    if all_gids:
        for panel, cfg, gid in await resolve_panels_for_groups(db, list(all_gids)):
            claim_cfg[(int(panel.id), int(gid))] = dict(cfg or {})

    user_panel_n: dict[tuple[int, int], int] = {}
    for uid, gids in user_gids.items():
        for (pid, gid), _cfg in claim_cfg.items():
            if gid in gids:
                user_panel_n[(uid, pid)] = user_panel_n.get((uid, pid), 0) + 1

    jobs: list[tuple[PanelAccount, Panel, User, UserPayload]] = []
    for a in reachable:
        user = a.user
        panel = a.panel
        if user is None or panel is None:
            skipped += 1
            continue
        gid = int(getattr(a, "group_id", 0) or 0)
        cfg = claim_cfg.get((int(a.panel_id), gid)) or next(
            (c for (pid, _g), c in claim_cfg.items() if pid == a.panel_id),
            {},
        )
        shared = user_panel_n.get((int(user.id), int(panel.id)), 0) > 1 and gid > 0
        preferred = preferred_remote_username(
            user, a, shared_panel=shared, group_id=gid or None
        )
        payload = build_user_payload(
            user,
            uuid=a.uuid,
            panel_config=cfg,
            remote_username=preferred,
            active_panel_count=max(
                1,
                len(
                    {
                        int(x.panel_id)
                        for x in reachable
                        if int(x.user_id) == int(user.id)
                    }
                ),
            ),
        )
        jobs.append((a, panel, user, payload))

    stats["attempted"] = len(jobs)
    stats["skipped_unreachable"] = skipped
    if not jobs:
        still_error_rows = [
            a
            for a in failed
            if a.status
            in (PanelAccountStatus.error, PanelAccountStatus.pending)
        ]
        end_error_users = {int(a.user_id) for a in still_error_rows}
        stats["remaining"] = len(still_error_rows)
        stats["users_remaining"] = len(end_error_users)
        stats["users_recovered"] = len(start_error_users - end_error_users)
        return stats

    adapters: dict[int, object] = {}
    for _a, panel, _u, _p in jobs:
        pid = int(panel.id)
        if pid not in adapters:
            # Plain copy — commit + long remote I/O must not touch ORM Panel.
            adapter = get_adapter(_freeze_panel_for_bg(panel))
            if account_ids is not None and panel.worker_id and panel.type != PanelType.astra:
                from app.services.worker_client import WorkerRoutedAdapter
                if not isinstance(adapter, WorkerRoutedAdapter):
                    raise RuntimeError(f"No route for worker {panel.worker_id}")
                adapter.require_worker = True
            adapters[pid] = adapter

    sem = asyncio.Semaphore(max(4, min(int(concurrency), 32)))
    create_timeout = float(per_remote_timeout)
    verify_timeout = min(8.0, max(4.0, create_timeout * 0.35))

    async def _remote(job: dict) -> AdapterResult:
        """Pure remote I/O — never touch ORM (post-commit MissingGreenlet)."""
        adapter = adapters[int(job["panel_id"])]
        payload: UserPayload = job["payload"]
        remote_id = job.get("remote_id")
        prefer_modify = bool(job.get("prefer_modify"))
        astra_username = str(job.get("astra_username") or payload.username or "")
        try:
            async with sem:
                if prefer_modify:
                    try:
                        mod = await asyncio.wait_for(
                            adapter.modify_user(payload),  # type: ignore[attr-defined]
                            timeout=create_timeout,
                        )
                        if mod.success or (account_ids is not None and not _is_not_found_err(mod.error)):
                            return mod
                        # Hard network refuse — don't spam create
                        if (
                            not _is_not_found_err(mod.error)
                            and _is_hard_down_err(mod.error)
                        ):
                            return mod
                        # Remote still there → never create a twin; keep modify error.
                        verified = await _verify_remote_user_exists(
                            adapter,
                            payload.username,
                            remote_id,
                            timeout=verify_timeout,
                        )
                        if verified:
                            return AdapterResult(
                                success=False,
                                error=(mod.error or "modify failed (remote exists)"),
                            )
                        # Truly missing → fall through to create
                    except asyncio.CancelledError:
                        raise
                    except asyncio.TimeoutError:
                        # Modify may have applied — verify before create
                        verified = await _verify_remote_user_exists(
                            adapter,
                            payload.username,
                            remote_id,
                            timeout=verify_timeout,
                        )
                        if verified:
                            return verified
                        if account_ids is not None:
                            return _fail_result("Timeout waiting for panel response")
                    except Exception as exc:  # noqa: BLE001
                        if account_ids is not None:
                            return _fail_result(_exc_msg(exc))

                # Already exists? Do not create a second remote user.
                verified = await _verify_remote_user_exists(
                    adapter,
                    payload.username,
                    remote_id,
                    timeout=verify_timeout,
                )
                if verified:
                    return verified

                # Only create when remote identity is missing / gone.
                return await create_user_with_collision_alias(
                    adapter,
                    payload,
                    astra_username=astra_username or payload.username,
                    panel_id=int(job["panel_id"]),
                    timeout=create_timeout,
                    max_alias_attempts=0 if account_ids is not None else 1,
                    probe_timeout=min(6.0, verify_timeout),
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            # Last chance: maybe remote already has the user
            try:
                verified = await _verify_remote_user_exists(
                    adapter,
                    payload.username,
                    remote_id,
                    timeout=verify_timeout,
                )
                if verified:
                    return verified
            except Exception:  # noqa: BLE001
                pass
            return _fail_result(_exc_msg(exc) or "خطای پنل")

    # Scale wall budget with job count so large error sets don't cancel mid-flight
    waves = max(1, (len(jobs) + max(1, concurrency) - 1) // max(1, concurrency))
    budget = min(
        300.0,
        max(float(overall_timeout), 20.0 + waves * float(per_remote_timeout)),
    )

    # Snapshot every field needed for remote I/O BEFORE commit/rollback.
    # Touching account.user after release → greenlet_spawn / await_only (xd2s).
    job_meta = [
        {
            "account_id": int(account.id),
            "panel_id": int(panel.id),
            "user_name": str(
                (user.username if user is not None else None) or payload.username or ""
            ),
            "astra_username": str(
                (user.username if user is not None else None) or payload.username or ""
            ),
            "payload": payload,
            "remote_id": (account.remote_id or "").strip() or None,
            "prefer_modify": bool((account.remote_username or "").strip()),
        }
        for account, panel, user, payload in jobs
    ]

    # Release DB connection before long remote I/O (idle pool kills otherwise).
    try:
        await db.commit()
    except Exception:  # noqa: BLE001
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass

    tasks = [asyncio.create_task(_remote(meta)) for meta in job_meta]
    _done, pending = await asyncio.wait(tasks, timeout=budget)
    for t in pending:
        t.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)

    now = datetime.now(timezone.utc)
    recovered = 0

    async def _apply_success(
        account: PanelAccount,
        panel: Panel,
        payload: UserPayload,
        remote: AdapterResult,
        user_name: str,
    ) -> None:
        nonlocal recovered
        account.status = PanelAccountStatus.active
        account.remote_username = (
            remote.remote_username or payload.username or user_name
        )
        account.remote_id = remote.remote_id or account.remote_id
        account.uuid = remote.uuid or account.uuid
        if remote.links:
            account.links = remote.links
        account.error_message = None
        account.last_sync_at = now
        panel.last_ok_at = now
        recovered += 1

    for meta, task in zip(job_meta, tasks):
        account = await db.get(PanelAccount, int(meta["account_id"]))
        panel = await db.get(Panel, int(meta["panel_id"]))
        payload = meta["payload"]
        user_name = str(meta["user_name"] or payload.username or "")
        if account is None:
            continue
        if panel is None:
            panel = account.panel
        if task in pending or task.cancelled():
            adapter = adapters.get(int(meta["panel_id"]))
            verified = None
            if adapter is not None:
                verified = await _verify_remote_user_exists(
                    adapter,
                    payload.username,
                    meta.get("remote_id") or account.remote_id,
                    timeout=verify_timeout,
                )
            if verified and verified.success and panel is not None:
                await _apply_success(account, panel, payload, verified, user_name)
            else:
                account.status = PanelAccountStatus.pending
                account.error_message = None
            continue
        try:
            remote = task.result()
        except asyncio.CancelledError:
            account.status = PanelAccountStatus.pending
            account.error_message = None
            continue
        except Exception as exc:  # noqa: BLE001
            remote = _fail_result(_exc_msg(exc) or "خطای پنل")

        if remote.success and panel is not None:
            await _apply_success(account, panel, payload, remote, user_name)
        elif account_ids is not None and ("worker unreachable" in (remote.error or "").lower() or _is_timeout_err(remote.error)):
            stats["skipped_unreachable"] += 1
            continue
        elif _is_hard_down_err(remote.error):
            account.status = PanelAccountStatus.error
            account.error_message = _format_remote_error(
                panel,
                action="به‌روزرسانی / ساخت",
                err=remote.error or "پنل در دسترس نیست",
                username=payload.username,
            )
        elif _is_unreachable_err(remote.error):
            account.status = PanelAccountStatus.pending
            account.error_message = None
        else:
            account.status = PanelAccountStatus.error
            account.error_message = _format_remote_error(
                panel,
                action="به‌روزرسانی / ساخت",
                err=remote.error or "ایجاد در پنل ناموفق",
                username=payload.username,
            )

    try:
        await db.flush()
        await db.commit()
    except Exception as exc:  # noqa: BLE001
        if account_ids is not None:
            raise
        logger.warning("retry-all flush/commit failed: %s", _exc_msg(exc))
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass

    for adapter in adapters.values():
        try:
            await adapter.close()  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass

    # Banner counts: re-query (ORM rows above may be detached after commit).
    try:
        rem_rows = (
            await db.execute(
                select(PanelAccount.user_id)
                .join(Panel, Panel.id == PanelAccount.panel_id)
                .where(
                    PanelAccount.status == PanelAccountStatus.error,
                    Panel.is_active.is_(True),
                )
            )
        ).all()
        end_error_users = {
            int(r[0])
            for r in rem_rows
            if r and r[0] is not None
        }
        remaining_n = len(rem_rows)
    except Exception:  # noqa: BLE001
        end_error_users = set()
        remaining_n = 0
    stats["recovered"] = recovered
    stats["remaining"] = remaining_n
    stats["users_remaining"] = len(end_error_users)
    stats["users_recovered"] = len(start_error_users - end_error_users)
    if "skipped_capacity" not in stats:
        stats["skipped_capacity"] = 0
    logger.info(
        "retry-all attempted=%s recovered=%s remaining_err=%s skipped=%s "
        "ok_panels=%s down_panels=%s budget=%.0fs dt=%.2fs",
        stats["attempted"],
        recovered,
        stats["remaining"],
        skipped,
        ",".join(panels_ok_names) or "-",
        ",".join(panels_down_names) or "-",
        budget,
        time.monotonic() - t0,
    )
    return stats


async def drop_inactive_panel_errors(db: AsyncSession, panel_id: int) -> int:
    """When a panel is turned off, clear its error/pending rows on all users."""
    result = await db.execute(
        select(PanelAccount).where(
            PanelAccount.panel_id == int(panel_id),
            PanelAccount.status.in_(
                (PanelAccountStatus.error, PanelAccountStatus.pending)
            ),
        )
    )
    rows = list(result.scalars().all())
    for a in rows:
        a.status = PanelAccountStatus.deleted
        a.error_message = None
        a.links = []
        a.links_by_group = {}
    if rows:
        await db.flush()
        logger.info(
            "drop inactive-panel errors panel=%s count=%s", panel_id, len(rows)
        )
    return len(rows)


async def clear_panel_account_share_links(
    db: AsyncSession, panel_id: int
) -> list[int]:
    """Wipe share links for every non-deleted account on this panel.

    Subscription feeds stop emitting those configs immediately (inactive panel
    is already filtered, but empty links keep hydrate/order paths clean).
    Returns touched user ids for feed-cache invalidation.
    """
    pid = int(panel_id)
    result = await db.execute(
        select(PanelAccount).where(
            PanelAccount.panel_id == pid,
            PanelAccount.status != PanelAccountStatus.deleted,
        )
    )
    rows = list(result.scalars().all())
    touched: list[int] = []
    seen: set[int] = set()
    for a in rows:
        a.links = []
        a.links_by_group = {}
        uid = int(a.user_id)
        if uid not in seen:
            seen.add(uid)
            touched.append(uid)
    if rows:
        await db.flush()
        logger.info(
            "clear panel share-links panel=%s accounts=%s users=%s",
            pid,
            len(rows),
            len(touched),
        )
    return touched


async def freeze_all_accounts_on_panel(panel_id: int) -> dict:
    """Disable every remote user on this panel (Marzban/Sanaei/Pasar/Rebecca/Astra).

    Used after an Astra panel is turned OFF. Local PanelAccount rows stay
    (status unchanged, links already cleared) so heal can re-enable later.
    Runs in its own DB session — safe as a background task.
    """
    from app.core.database import AsyncSessionLocal

    pid = int(panel_id)
    stats = {"accounts": 0, "ok": 0, "fail": 0, "skipped": 0}
    t0 = time.monotonic()
    try:
        async with AsyncSessionLocal() as db:
            panel = await db.get(Panel, pid)
            if panel is None:
                return stats
            # Panel may already be inactive — that is expected.

            gp = await db.execute(
                select(GroupPanel).where(GroupPanel.panel_id == pid)
            )
            claim_cfg: dict[int, dict] = {}
            any_cfg: dict = {}
            for link in gp.scalars().all():
                cfg = dict(link.config or {})
                claim_cfg[int(link.group_id)] = cfg
                if cfg and not any_cfg:
                    any_cfg = cfg

            result = await db.execute(
                select(PanelAccount)
                .where(
                    PanelAccount.panel_id == pid,
                    PanelAccount.status != PanelAccountStatus.deleted,
                )
                .options(
                    selectinload(PanelAccount.panel),
                    selectinload(PanelAccount.user),
                )
            )
            accounts = list(result.scalars().unique().all())
            stats["accounts"] = len(accounts)
            if not accounts:
                return stats

            # Ensure links stay empty even if caller skipped clear
            for a in accounts:
                a.links = []
                a.links_by_group = {}
            await db.commit()

            sem = _remote_sem()

            async def _freeze_remote(account: PanelAccount) -> str:
                """Return ok | fail | skipped."""
                p = account.panel
                user = account.user
                if p is None or user is None:
                    return "fail"
                uname = (account.remote_username or user.username or "").strip()
                if not uname:
                    return "skipped"  # never provisioned

                gid = int(getattr(account, "group_id", 0) or 0)
                cfg = dict(claim_cfg.get(gid) or any_cfg or {})
                rid = (account.remote_id or "").strip()
                if rid:
                    cfg["_remote_id"] = rid

                payload = build_user_payload(
                    user,
                    uuid=account.uuid,
                    panel_config=cfg,
                    used_raw_on_panel=int(account.used_traffic or 0),
                    remote_username=uname,
                )
                # Force remote freeze regardless of Astra user status
                payload.status = "disabled"
                used_r = max(0, int(account.used_traffic or 0))
                if int(user.data_limit or 0) > 0:
                    payload.data_limit = max(1, used_r) if used_r > 0 else 1

                last_err: str | None = None
                for attempt in range(3):
                    adapter = get_adapter(p)
                    try:
                        async with sem:
                            res = await asyncio.wait_for(
                                adapter.modify_user(payload),
                                timeout=18.0,
                            )
                        if res.success or _is_not_found_err(res.error):
                            return "ok"
                        last_err = res.error
                    except Exception as exc:  # noqa: BLE001
                        last_err = _exc_msg(exc)
                    finally:
                        try:
                            await adapter.close()  # type: ignore[attr-defined]
                        except Exception:
                            pass
                    if attempt < 2:
                        await asyncio.sleep(0.3 + attempt * 0.2)

                logger.warning(
                    "freeze-panel panel=%s account=%s user=%s fail=%s",
                    pid,
                    account.id,
                    uname,
                    last_err,
                )
                return "fail"

            # Astra node clients: upsert on shared session (avoids SQLite lock)
            astra_accounts: list[PanelAccount] = []
            remote_jobs: list[PanelAccount] = []
            for a in accounts:
                p = a.panel
                if p is not None and p.type == PanelType.astra:
                    astra_accounts.append(a)
                else:
                    remote_jobs.append(a)

            if astra_accounts:
                from app.services import astra_node as astra_node_svc

                panel_row = await db.get(Panel, pid)
                if panel_row is not None:
                    for account in astra_accounts:
                        user = account.user
                        uname = (
                            (
                                account.remote_username
                                or (user.username if user else "")
                                or ""
                            ).strip()
                        )
                        if not uname or user is None:
                            stats["skipped"] += 1
                            continue
                        try:
                            await astra_node_svc.upsert_client(
                                db,
                                panel_row,
                                email=uname,
                                uuid=account.uuid,
                                data_limit=max(1, int(account.used_traffic or 0)) or 1,
                                expire=0,
                                enable=False,
                                limit_ip=0,
                                rebuild=False,
                                sync_nginx=False,
                            )
                            stats["ok"] += 1
                        except Exception:  # noqa: BLE001
                            stats["fail"] += 1
                            logger.exception(
                                "freeze-panel astra account=%s failed", account.id
                            )
                    try:
                        await astra_node_svc.rebuild_xray_config(db, panel_row)
                    except Exception:  # noqa: BLE001
                        logger.exception("freeze-panel astra rebuild panel=%s", pid)
                    await db.commit()

            if remote_jobs:
                outcomes = await asyncio.gather(
                    *[_freeze_remote(a) for a in remote_jobs],
                    return_exceptions=True,
                )
                for o in outcomes:
                    if o == "ok":
                        stats["ok"] += 1
                    elif o == "skipped":
                        stats["skipped"] += 1
                    else:
                        stats["fail"] += 1
                        if not isinstance(o, str):
                            logger.warning("freeze-panel gather err: %s", o)

            try:
                from app.api.subscription import invalidate_user_feed_cache

                uids = sorted({int(a.user_id) for a in accounts})
                if uids:
                    invalidate_user_feed_cache(*uids)
            except Exception:  # noqa: BLE001
                pass

            logger.info(
                "freeze-panel panel=%s accounts=%s ok=%s fail=%s skipped=%s dt=%.2fs",
                pid,
                stats["accounts"],
                stats["ok"],
                stats["fail"],
                stats["skipped"],
                time.monotonic() - t0,
            )
    except Exception:  # noqa: BLE001
        stats["fail"] += 1
        logger.exception("freeze-panel panel=%s fatal", pid)
    return stats


async def heal_failed_panel_accounts_batch(
    *,
    limit_users: int = 25,
) -> int:
    """Retry error/pending panel accounts (probe-first, parallel by panel).

    Used by background heal loop and subscription maintain — when a panel
    comes back online, configs appear on the next successful heal.
    """
    if _bulk_retry_lock.locked():
        return 0
    from app.core.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        try:
            stats = await retry_all_failed_accounts(
                db,
                overall_timeout=160.0,
                per_remote_timeout=18.0,
                probe_timeout=10.0,
                concurrency=18,
                # Prefer finishing a fair batch on healthy panels
                limit_accounts=max(120, int(limit_users) * 8),
            )
            healed = int(stats.get("users_recovered") or 0)
            if healed:
                logger.info(
                    "heal bulk recovered_users=%s remaining=%s",
                    healed,
                    stats.get("remaining"),
                )
            return healed
        except Exception as exc:  # noqa: BLE001
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
            logger.warning("heal bulk retry failed: %s", _exc_msg(exc))
            return 0


def _normalize_config_tag(raw: object) -> str:
    # Shared with link_remark — never mid-cut coefficients like x1.2 → x1
    from app.services.link_remark import _clip_config_tag

    return _clip_config_tag(raw)


def _link_protocol(link: str) -> str:
    """Normalize share-link scheme to a protocol key (vless / shadowsocks / …)."""
    raw = (link or "").strip().lower()
    if not raw:
        return ""
    if raw.startswith("ss://"):
        return "shadowsocks"
    if "://" not in raw:
        return ""
    scheme = raw.split("://", 1)[0].strip()
    if scheme in ("ss", "shadowsocks"):
        return "shadowsocks"
    if scheme in ("hy2", "hysteria2"):
        return "hysteria2"
    return scheme


def _group_config_protocols(config: dict | None) -> set[str]:
    """Protocols this group expects on its panel (from GroupPanel.config)."""
    cfg = config or {}
    out: set[str] = set()
    for p in cfg.get("protocols") or []:
        key = str(p or "").strip().lower()
        if not key:
            continue
        if key in ("ss", "shadowsocks"):
            out.add("shadowsocks")
        elif key in ("hy2", "hysteria2"):
            out.add("hysteria2")
        else:
            out.add(key)
    inbounds = cfg.get("inbounds")
    if isinstance(inbounds, dict):
        for k in inbounds.keys():
            key = str(k or "").strip().lower()
            if not key:
                continue
            if key in ("ss", "shadowsocks"):
                out.add("shadowsocks")
            elif key in ("hy2", "hysteria2"):
                out.add("hysteria2")
            else:
                out.add(key)
    return out


def _link_fit_group_config(link: str, config: dict | None) -> str:
    """How well a share link matches a group's panel config.

    Returns:
      - ``specific``: group filters by protocol and this link matches
      - ``broad``: group has no protocol filter (PasarGuard/Sanaei) — claims all on panel
      - ``no``: group filters by protocol and this link does not match
    """
    protos = _group_config_protocols(config)
    if not protos:
        return "broad"
    lp = _link_protocol(link)
    if not lp or lp in ("http", "https"):
        # Not yet expanded /sub or unknown — don't force a protocol group
        return "broad"
    return "specific" if lp in protos else "no"


def _remote_group_ids(config: dict | None) -> list[int]:
    cfg = config or {}
    raw = cfg.get("remote_group_ids") or cfg.get("group_ids") or []
    out: list[int] = []
    for x in raw:
        try:
            out.append(int(x))
        except (TypeError, ValueError):
            continue
    return out


def _partition_links_by_protocol(
    all_links: list[str],
    claims: list[dict],
) -> dict[str, list[str]] | None:
    """Split links by Marzban-style protocol filters.

    Returns None when any claim has no protocol filter (needs remote partition)
    while multiple claims share the panel — caller must use remote_group split.
    """
    from app.adapters.http_utils import is_share_link

    if not claims:
        return {}
    specific = [c for c in claims if _group_config_protocols(c.get("config"))]
    broad = [c for c in claims if not _group_config_protocols(c.get("config"))]
    # Ambiguous PasarGuard/Sanaei multi-group share → cannot protocol-split
    if len(broad) > 1:
        return None
    if not specific and len(claims) == 1:
        gid = str(claims[0]["group_id"])
        return {gid: [l for l in all_links if is_share_link(l)]}

    out: dict[str, list[str]] = {str(c["group_id"]): [] for c in claims}
    assigned: set[str] = set()
    for link in all_links:
        if not is_share_link(link) or link in assigned:
            continue
        hit = False
        for c in specific:
            if _link_fit_group_config(link, c.get("config")) == "specific":
                out[str(c["group_id"])].append(link)
                assigned.add(link)
                hit = True
                break
        if hit:
            continue
        # leftovers → single broad claim, else first specific
        if broad:
            out[str(broad[0]["group_id"])].append(link)
            assigned.add(link)
        elif specific:
            out[str(specific[0]["group_id"])].append(link)
            assigned.add(link)
    return out


_partition_locks: dict[str, asyncio.Lock] = {}


async def _partition_pasarguard_by_remote_groups(
    user: User,
    account: PanelAccount,
    claims: list[dict],
) -> dict[str, list[str]] | None:
    """Fetch link sets per remote_group_ids by briefly switching PG group membership.

    Restores original group_ids afterwards. Locked per remote user.
    """
    from app.adapters.base import UserPayload
    from app.adapters.http_utils import expand_subscription_links, is_share_link, make_client

    panel = account.__dict__.get("panel")
    if panel is None:
        return None
    ptype = getattr(panel, "type", None)
    ptype_s = ptype.value if hasattr(ptype, "value") else str(ptype or "")
    if ptype_s != "pasarguard":
        return None

    # frozenset(remote_gids) → [astra group_ids]
    buckets: dict[frozenset[int], list[int]] = {}
    for c in claims:
        rids = frozenset(_remote_group_ids(c.get("config")))
        if not rids:
            return None
        buckets.setdefault(rids, []).append(int(c["group_id"]))
    if len(buckets) <= 1:
        return None

    uname = (account.remote_username or user.username or "").strip()
    if not uname:
        return None

    lock_key = f"{panel.id}:{uname}"
    lock = _partition_locks.setdefault(lock_key, asyncio.Lock())
    adapter = get_adapter(panel)

    async with lock:
        try:
            cur = await adapter.get_usage(uname, expand_links=False)
            if not cur or not cur.success:
                return None
            raw = cur.raw if isinstance(cur.raw, dict) else {}
            original_gids = [int(x) for x in (raw.get("group_ids") or []) if x is not None]
            if not original_gids:
                original_gids = sorted({i for s in buckets for i in s})

            base_payload = UserPayload(
                username=uname,
                data_limit=int(user.data_limit or 0),
                expire=int(user.expire or 0) or None,
                status=user.status.value if hasattr(user.status, "value") else str(user.status),
                note=getattr(user, "note", None),
                config={},
            )
            out: dict[str, list[str]] = {}
            client = make_client(
                panel.base_url,
                bool((panel.meta or {}).get("verify_ssl", False)),
                timeout=8.0,
                xhr=False,
            )
            try:
                for rids, gids in buckets.items():
                    base_payload.config = {"remote_group_ids": list(rids), "group_ids": list(rids)}
                    mod = await adapter.modify_user(base_payload)
                    if not mod.success:
                        logger.warning(
                            "tag-partition modify failed user=%s gids=%s: %s",
                            uname,
                            list(rids),
                            mod.error,
                        )
                        continue
                    res = await adapter.get_usage(uname, expand_links=False)
                    raw_links = [str(x).strip() for x in (res.links or []) if x]
                    shares = [x for x in raw_links if is_share_link(x)]
                    if not shares and raw_links:
                        try:
                            shares = await asyncio.wait_for(
                                expand_subscription_links(client, raw_links), timeout=10
                            )
                        except Exception:  # noqa: BLE001
                            shares = []
                    shares = [x for x in (shares or []) if is_share_link(x)]
                    for gid in gids:
                        out[str(gid)] = list(shares)
            finally:
                await client.aclose()
                # Always restore full membership
                base_payload.config = {
                    "remote_group_ids": original_gids,
                    "group_ids": original_gids,
                }
                try:
                    await adapter.modify_user(base_payload)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("tag-partition restore failed user=%s: %s", uname, exc)

            return out if out else None
        except Exception as exc:  # noqa: BLE001
            logger.warning("tag-partition error user=%s: %s", uname, exc)
            return None


async def ensure_account_links_by_group(
    user: User,
    account: PanelAccount,
    claims: list[dict],
    *,
    allow_remote: bool = False,
) -> dict[str, list[str]]:
    """Return astra_group_id → links for this panel account (partitioned).

    On the subscription GET path pass ``allow_remote=False`` so we never hit
    remotes (stable + fast). BG/provision may pass ``allow_remote=True``.
    """
    from app.adapters.http_utils import is_share_link

    panel_claims = [c for c in claims if int(c.get("panel_id") or 0) == int(account.panel_id)]
    all_links = [str(x).strip() for x in (account.links or []) if x and is_share_link(str(x))]
    if not panel_claims:
        return {}
    if not all_links:
        return {str(c["group_id"]): [] for c in panel_claims}

    if len(panel_claims) == 1:
        gid = str(panel_claims[0]["group_id"])
        mapping = {gid: list(all_links)}
        account.links_by_group = mapping
        return mapping

    # 1) Protocol split (Marzban Direct=vless / Tunnel=ss)
    local = _partition_links_by_protocol(all_links, panel_claims)
    if local is not None:
        account.links_by_group = local
        return local

    # 2) Cached remote partition — only when it covers EVERY share link
    cached = getattr(account, "links_by_group", None) or {}
    if isinstance(cached, dict) and cached:
        want = {str(c["group_id"]) for c in panel_claims}
        if want <= {str(k) for k in cached.keys()}:
            total = sum(
                len(v or []) for k, v in cached.items() if str(k) in want
            )
            if total == len(all_links):
                return {
                    str(k): list(v or [])
                    for k, v in cached.items()
                    if str(k) in want
                }

    # 3) PasarGuard remote partition — never on hot sub GET
    if allow_remote:
        remote = await _partition_pasarguard_by_remote_groups(
            user, account, panel_claims
        )
        if remote:
            account.links_by_group = remote
            return remote

    # 4) Last resort — first claim only (avoids wrong tag on every group)
    gid = str(panel_claims[0]["group_id"])
    mapping = {gid: list(all_links)}
    for c in panel_claims[1:]:
        mapping.setdefault(str(c["group_id"]), [])
    account.links_by_group = mapping
    return mapping


async def resolve_group_panel_claims(db: AsyncSession, user: User) -> list[dict]:
    """User's group→panel claims with config_tag + GroupPanel.config (fresh from DB).

    Excludes inactive panels and disabled sales groups so every sub respects
    admin filters consistently.
    """
    from sqlalchemy import select

    from app.models.group import Group, GroupPanel, UserGroup
    from app.models.panel import Panel

    ug = await db.execute(select(UserGroup.group_id).where(UserGroup.user_id == user.id))
    gids = [int(r[0]) for r in ug.all() if r[0] is not None]
    if not gids:
        return []

    g_rows = await db.execute(
        select(
            Group.id,
            Group.config_tag,
            Group.name,
            Group.order_kind,
            Group.usage_cost,
        )
        .where(Group.id.in_(gids), Group.is_disabled.is_(False))
        .order_by(Group.id.asc())
    )
    from app.services.ping_category_order import normalize_order_kind as _nok_claim

    meta_by_gid = {
        int(gid): (
            _normalize_config_tag(tag),
            str(name or ""),
            _nok_claim(str(order_kind or "other")),
            usage_cost,
        )
        for gid, tag, name, order_kind, usage_cost in g_rows.all()
    }
    active_gids = list(meta_by_gid.keys())
    if not active_gids:
        return []

    pl = await db.execute(
        select(GroupPanel.group_id, GroupPanel.panel_id, GroupPanel.config)
        .join(Panel, Panel.id == GroupPanel.panel_id)
        .where(
            GroupPanel.group_id.in_(active_gids),
            Panel.is_active.is_(True),
        )
        .order_by(GroupPanel.group_id.asc())
    )
    claims: list[dict] = []
    for gid, pid, cfg in pl.all():
        pid_i = int(pid or 0)
        if not pid_i:
            continue
        tag, name, order_kind, usage_cost = meta_by_gid.get(
            int(gid), ("", "", "other", None)
        )
        claims.append(
            {
                "group_id": int(gid),
                "panel_id": pid_i,
                "tag": tag,
                "name": name,
                "order_kind": order_kind,
                "usage_cost": usage_cost,
                "config": cfg if isinstance(cfg, dict) else {},
            }
        )
    return claims


def _claims_from_loaded_groups(user: User) -> list[dict]:
    groups = list(getattr(user, "groups", None) or user.__dict__.get("groups") or [])
    claims: list[dict] = []
    for group in sorted(groups, key=lambda g: int(getattr(g, "id", 0) or 0)):
        if bool(getattr(group, "is_disabled", False)):
            continue
        tag = _normalize_config_tag(getattr(group, "config_tag", None))
        from app.services.ping_category_order import normalize_order_kind as _nok

        order_kind = _nok(str(getattr(group, "order_kind", None) or "other"))
        usage_cost = getattr(group, "usage_cost", None)
        for gpl in getattr(group, "panel_links", None) or []:
            pid = int(getattr(gpl, "panel_id", 0) or 0)
            if not pid:
                continue
            panel = getattr(gpl, "panel", None)
            if panel is not None and not bool(getattr(panel, "is_active", True)):
                continue
            cfg = getattr(gpl, "config", None)
            claims.append(
                {
                    "group_id": int(getattr(group, "id", 0) or 0),
                    "panel_id": pid,
                    "tag": tag,
                    "name": str(getattr(group, "name", "") or ""),
                    "order_kind": order_kind,
                    "usage_cost": usage_cost,
                    "config": cfg if isinstance(cfg, dict) else {},
                }
            )
    return claims


def _panel_is_active(panel) -> bool:
    if panel is None:
        return False
    return bool(getattr(panel, "is_active", True))


async def resolve_panel_config_tags(db: AsyncSession, user: User) -> dict[int, str]:
    """Legacy panel_id → tag map (first non-empty). Prefer per-link claims instead."""
    claims = await resolve_group_panel_claims(db, user)
    out: dict[int, str] = {}
    for claim in claims:
        pid = int(claim["panel_id"])
        tag = _normalize_config_tag(claim.get("tag"))
        if pid and tag and pid not in out:
            out[pid] = tag
    return out


def _config_hidden(link: str) -> bool:
    """Skip share links whose host:port[+header] is globally hidden from all subs."""
    try:
        from app.services.config_hides import is_hidden

        return bool(is_hidden(link))
    except Exception:  # noqa: BLE001
        return False


async def collect_links(
    user: User,
    *,
    include_notices: bool = False,
    include_hidden: bool = False,
    db: AsyncSession | None = None,
    live_rebuild: bool = True,
    rank_operator: str | None = None,
) -> list[str]:
    rows = await collect_links_detailed(
        user,
        include_notices=include_notices,
        include_hidden=include_hidden,
        db=db,
        live_rebuild=live_rebuild,
        rank_operator=rank_operator,
    )
    return [row["link"] for row in rows if row.get("link")]


async def collect_links_detailed(
    user: User,
    *,
    include_notices: bool = True,
    include_hidden: bool = False,
    db: AsyncSession | None = None,
    live_rebuild: bool = True,
    rank_operator: str | None = None,
) -> list[dict]:
    """All unique share links across panels.

    Order (every sub — client feed + HTML):
      1) status row (✨ user - remain - days ✨) — always, live values
      2) promo rows — up to 2 when enabled in settings
      3) group notices (کانفیگ اضافه) — optional, unchanged text
      4) real configs — up to 60 مستقیم then تانل / گیمینگ / leftover

    Each real config gets the ``config_tag`` of the Astra group that owns it:
    protocol split for Marzban, remote_group_ids partition for PasarGuard.

    ``include_hidden=True`` keeps globally-hidden endpoints (config-order admin).
    ``live_rebuild=False`` (subscription hot path): use cached account.links +
    in-memory group graph — no Astra live rewrite / no extra claims SQL.
    """
    from app.adapters.http_utils import is_share_link
    from app.services.link_remark import (
        apply_display_name,
        build_promo_row,
        build_status_row,
        notice_rows_from_groups,
        quota_block_notices,
    )
    from app.services.sub_links import sanitize_vpn_share_link
    from app.services.site_settings import (
        get_promo_config_texts_for_user,
        get_status_line_template,
        get_status_panel_label,
    )

    used = int(user.used_traffic or 0)
    limit = int(user.data_limit or 0)
    # Status line uses login username (stable), not display_name
    status_name = (getattr(user, "username", None) or "user").strip() or "user"
    user_status_s = (
        user.status.value
        if hasattr(getattr(user, "status", None), "value")
        else str(getattr(user, "status", "") or "")
    )
    expire_ts = getattr(user, "expire", None)
    if getattr(user, "status", None) == UserStatus.on_hold:
        hold_dur = _on_hold_duration_seconds(user)
        if hold_dur > 0:
            expire_ts = int(time.time()) + hold_dur
    groups = list(getattr(user, "groups", None) or user.__dict__.get("groups") or [])

    # Prefer fresh order_kind/usage_cost from DB when available so admin
    # «نوع ترتیب ساب» changes apply on the next /sub hit (not a stale graph).
    loaded_claims = _claims_from_loaded_groups(user)
    if db is not None:
        try:
            claims = await resolve_group_panel_claims(db, user)
        except Exception:  # noqa: BLE001
            claims = loaded_claims
        if not claims:
            claims = loaded_claims
    else:
        claims = loaded_claims

    from app.services.ping_category_order import normalize_order_kind

    tag_by_gid = {str(c["group_id"]): _normalize_config_tag(c.get("tag")) for c in claims}
    kind_by_gid: dict[str, str] = {}
    cost_by_gid: dict[str, object] = {}
    tag_by_panel: dict[int, str] = {}
    kind_by_panel: dict[int, str] = {}
    cost_by_panel: dict[int, object] = {}
    for c in claims:
        gid_s = str(c["group_id"])
        pid_c = int(c.get("panel_id") or 0)
        t = _normalize_config_tag(c.get("tag"))
        ok = normalize_order_kind(str(c.get("order_kind") or "other"))
        uc = c.get("usage_cost")
        if gid_s not in kind_by_gid:
            kind_by_gid[gid_s] = ok
            cost_by_gid[gid_s] = uc
        if pid_c and t and pid_c not in tag_by_panel:
            tag_by_panel[pid_c] = t
        # Prefer a real bucket over «other» when several groups share a panel
        if pid_c:
            prev_k = kind_by_panel.get(pid_c)
            if prev_k is None or (
                prev_k == "other" and ok != "other"
            ):
                kind_by_panel[pid_c] = ok
                cost_by_panel[pid_c] = uc

    def _tag_for(gid: object, pid: int) -> str:
        if gid is not None:
            t = tag_by_gid.get(str(int(gid)), "") or ""
            if t:
                return t
        return tag_by_panel.get(int(pid), "") or ""

    def _kind_cost_for(gid: object, pid: int) -> tuple[str, object]:
        if gid is not None:
            gs = str(int(gid))
            if gs in kind_by_gid:
                return kind_by_gid[gs], cost_by_gid.get(gs)
        return (
            kind_by_panel.get(int(pid), "other"),
            cost_by_panel.get(int(pid)),
        )

    head: list[dict] = [
        build_status_row(
            username=status_name,
            used=used,
            limit=limit,
            expire=expire_ts,
            template=get_status_line_template(),
            panel_label=get_status_panel_label(),
            user_status=user_status_s,
        )
    ]
    # Always show on feed+HTML when volume/time finished (apps can still update)
    head.extend(quota_block_notices(user_status_s))
    # #Time in promo = this sub update (feed fetch) as Jalali day+month.
    from datetime import datetime, timezone as _tz

    _promo_updated_at = datetime.now(_tz.utc)
    for promo_text in get_promo_config_texts_for_user(
        include_first=bool(getattr(user, "include_promo_first", True))
    ):
        promo = build_promo_row(promo_text, updated_at=_promo_updated_at)
        if promo:
            head.append(promo)

    notices = notice_rows_from_groups(groups) if include_notices else []
    rows: list[dict] = []
    seen: set[str] = set()
    by_link: dict[str, dict] = {}

    def _emit(text: str, **fields: object) -> None:
        if not include_hidden:
            clean = sanitize_vpn_share_link(text)
            if not clean:
                return
            text = clean
        # Never let loopback / placeholder share links eat the 99-cap slots
        try:
            from app.services.config_locations import extract_link_endpoint

            ep = extract_link_endpoint(text)
            if ep:
                host_l = str(ep[0] or "").strip().lower().strip("[]")
                if host_l in ("127.0.0.1", "0.0.0.0", "::1", "localhost"):
                    return
        except Exception:  # noqa: BLE001
            pass
        gid_f = fields.get("group_id")
        pid_f = int(fields.get("panel_id") or 0)
        if "order_kind" not in fields or "usage_cost" not in fields:
            kind, cost = _kind_cost_for(gid_f, pid_f)
            fields.setdefault("order_kind", kind)
            fields.setdefault("usage_cost", cost)
        link_key = text if include_hidden else text.split("#", 1)[0]
        prev = by_link.get(link_key)
        if prev is not None:
            new_tag = str(fields.get("config_tag") or "").strip()
            if new_tag and not str(prev.get("config_tag") or "").strip():
                prev["config_tag"] = new_tag
                if fields.get("group_id") is not None:
                    prev["group_id"] = fields.get("group_id")
            # Prefer a real order_kind over leftover "other" on duplicate links
            new_kind = str(fields.get("order_kind") or "other")
            old_kind = str(prev.get("order_kind") or "other")
            if new_kind != "other" and old_kind == "other":
                prev["order_kind"] = new_kind
                prev["usage_cost"] = fields.get("usage_cost")
                if fields.get("group_id") is not None:
                    prev["group_id"] = fields.get("group_id")
            # Keep earliest account created_at across duplicate emits
            new_ca = fields.get("created_at")
            old_ca = prev.get("created_at")
            if new_ca and (not old_ca or str(new_ca) < str(old_ca)):
                prev["created_at"] = new_ca
            return
        seen.add(text)
        row = {"link": text, **fields}
        by_link[link_key] = row
        rows.append(row)

    # Only emit configs for live (panel × group) claims — not merely group membership
    # (a panel removed from a group must leave the sub even before remote delete finishes).
    claim_keys = {
        (int(c["panel_id"]), int(c["group_id"]))
        for c in claims
        if c.get("panel_id") is not None and c.get("group_id") is not None
    }
    claim_panel_ids = {pid for pid, _gid in claim_keys}

    def _account_in_membership(account: PanelAccount) -> bool:
        gid = getattr(account, "group_id", None)
        if gid is not None:
            return (int(account.panel_id), int(gid)) in claim_keys
        # Legacy merged row: keep only if panel still claimed by a current group
        return int(account.panel_id) in claim_panel_ids

    blocked_user = user.status in (
        UserStatus.limited,
        UserStatus.expired,
        UserStatus.disabled,
    )

    def _panel_write_blocked(panel: object | None) -> bool:
        """PasarGuard admin limited → remotes cannot be disabled; drop from exhausted sub."""
        if panel is None:
            return False
        meta = getattr(panel, "meta", None) or {}
        if not isinstance(meta, dict):
            return False
        return bool(meta.get("pg_admin_write_blocked"))

    # Probe / AstraPing (include_hidden): every live account with links — including
    # temporarily inactive panels — so the app can clean the full inventory.
    # Normal clients: only active panels still claimed by the user's groups.
    active_accounts = [
        a
        for a in (user.panel_accounts or [])
        if a.status
        in (
            PanelAccountStatus.active,
            PanelAccountStatus.error,
            PanelAccountStatus.pending,
        )
        and (
            include_hidden
            or (
                _panel_is_active(
                    a.__dict__.get("panel") or getattr(a, "panel", None)
                )
                and (not claim_keys or _account_in_membership(a))
                # Exhausted users: omit write-blocked PG panels so refresh drops dead configs
                and not (
                    blocked_user
                    and _panel_write_blocked(
                        a.__dict__.get("panel") or getattr(a, "panel", None)
                    )
                )
            )
        )
    ]

    # Astra live rewrite is local SQL — skip on the tunneled /sub GET so nginx
    # never waits. Outbound add/toggle already rewrites PanelAccount.links.
    astra_mutated = False
    if live_rebuild and db is not None:
        from app.models.panel import PanelType
        from app.services import astra_node as astra_node_svc

        astra_links_cache: dict[int, dict[str, list[str]]] = {}
        for acc in active_accounts:
            panel = acc.__dict__.get("panel") or getattr(acc, "panel", None)
            if panel is None or getattr(panel, "type", None) != PanelType.astra:
                continue
            pid = int(acc.panel_id)
            if pid not in astra_links_cache:
                try:
                    astra_links_cache[pid] = await astra_node_svc.share_links_by_email(
                        db, panel
                    )
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "astra live links failed panel=%s", pid, exc_info=True
                    )
                    astra_links_cache[pid] = {}
            email = (acc.remote_username or "").strip()
            uname = (getattr(user, "username", None) or "").strip()
            fresh = list(astra_links_cache[pid].get(email) or [])
            if not fresh and uname:
                fresh = list(astra_links_cache[pid].get(uname) or [])
            if not fresh:
                continue
            if list(acc.links or []) != fresh:
                acc.links = fresh
                acc.links_by_group = None
                astra_mutated = True

    # Per-group accounts already own one group's links; legacy merged rows still partition
    need_partition = [
        a for a in active_accounts if not getattr(a, "group_id", None)
    ]
    partitioned_map: dict[int, dict[str, list[str]]] = {}
    if need_partition:
        partitioned = await asyncio.gather(
            *[
                ensure_account_links_by_group(
                    user, a, claims, allow_remote=False
                )
                for a in need_partition
            ],
            return_exceptions=True,
        )
        for account, by_group in zip(need_partition, partitioned):
            if isinstance(by_group, Exception) or not isinstance(by_group, dict):
                logger.warning(
                    "links_by_group failed panel=%s: %s", account.panel_id, by_group
                )
                partitioned_map[account.id] = {}
            else:
                partitioned_map[account.id] = by_group

    for account in active_accounts:
        panel = account.__dict__.get("panel")
        panel_name = getattr(panel, "name", None) if panel is not None else None
        label = panel_name or f"پنل #{account.panel_id}"
        pid = int(account.panel_id)
        acct_gid = getattr(account, "group_id", None)
        created_raw = getattr(account, "created_at", None)
        created_at = None
        if created_raw is not None:
            try:
                created_at = created_raw.isoformat()
            except Exception:  # noqa: BLE001
                created_at = str(created_raw)

        if acct_gid is not None:
            # Dedicated per-group remote account — all its links belong to that group
            tag = _tag_for(acct_gid, pid)
            for link in account.links or []:
                text = (link or "").strip()
                if not text or not is_share_link(text):
                    continue
                if not include_hidden and _config_hidden(text):
                    continue
                _emit(
                    text,
                    panel=label,
                    panel_id=pid,
                    config_tag=tag,
                    group_id=int(acct_gid),
                    created_at=created_at,
                )
            continue

        panel_claims = [c for c in claims if int(c.get("panel_id") or 0) == pid]
        by_group = partitioned_map.get(account.id) or {}

        if not panel_claims:
            for link in account.links or []:
                text = (link or "").strip()
                if not text or not is_share_link(text):
                    continue
                if not include_hidden and _config_hidden(text):
                    continue
                _emit(
                    text,
                    panel=label,
                    panel_id=pid,
                    config_tag=_tag_for(acct_gid, pid),
                    group_id=int(acct_gid) if acct_gid is not None else None,
                    created_at=created_at,
                )
            continue

        if not by_group:
            local = _partition_links_by_protocol(
                [str(x).strip() for x in (account.links or []) if x],
                panel_claims,
            )
            if local:
                by_group = local
            else:
                by_group = {
                    str(panel_claims[0]["group_id"]): [
                        str(x).strip()
                        for x in (account.links or [])
                        if x and is_share_link(str(x))
                    ]
                }

        for gid in sorted(by_group.keys(), key=lambda x: int(x) if str(x).isdigit() else 0):
            gid_i = int(gid) if str(gid).isdigit() else 0
            tag = _tag_for(gid_i, pid)
            for link in by_group.get(gid) or []:
                text = (link or "").strip()
                if not text or not is_share_link(text):
                    continue
                if not include_hidden and _config_hidden(text):
                    continue
                _emit(
                    text,
                    panel=label,
                    panel_id=pid,
                    config_tag=tag,
                    group_id=gid_i,
                    created_at=created_at,
                )

    if astra_mutated and live_rebuild and db is not None:
        try:
            await db.flush()
        except Exception:  # noqa: BLE001
            pass

    # Dedupe by endpoint fingerprint, then arrange THIS user's inventory by
    # group.order_kind (60 direct → 18 tunnel → 2 gaming → 20 leftover).
    # Ping/app scores only reorder inside a slot — never move across buckets.
    from app.services.config_locations import (
        extract_link_client_id,
        extract_link_endpoint,
        extract_link_match_host,
        extract_link_path,
        extract_link_remark_key,
        try_normalize_endpoint,
    )
    from app.services.config_orders import (
        has_operator_order_map,
        is_manual_order_locked,
        link_avg_ping,
        link_order_index,
        to_ping_operator,
    )
    from app.services.ping_category_order import (
        DIRECT_SLOT,
        GAMING_SLOT,
        LEFTOVER_SLOT,
        SUB_MAX_CONFIGS,
        TUNNEL_SLOT,
        arrange_subscription_rows,
        normalize_order_kind,
        pick_random_leftover,
    )

    full_sub = bool(getattr(user, "full_subscription", False))
    # Probe / AstraPing (include_hidden): keep every distinct share URI so the
    # app can test/clean the full inventory. Normal clients still fingerprint-
    # collapse identical endpoints so the curated 100 feed stays clean.
    if include_hidden:
        for row in rows:
            row["order_kind"] = normalize_order_kind(
                str(row.get("order_kind") or "other")
            )
    else:
        by_fp: dict[tuple, dict] = {}
        no_fp: list[dict] = []
        for row in rows:
            row["order_kind"] = normalize_order_kind(
                str(row.get("order_kind") or "other")
            )
            link = str(row.get("link") or "")
            ep = extract_link_endpoint(link)
            key: tuple | None = None
            if full_sub:
                # The same endpoint can have multiple valid transports or credentials.
                key = (link.split("#", 1)[0],)
            elif ep:
                mh = extract_link_match_host(link) or ""
                norm = try_normalize_endpoint(ep[0], ep[1], mh)
                if norm:
                    path = extract_link_path(link)
                    remark = extract_link_remark_key(link)
                    # Never silently collapse distinct clients that share host:port:sni
                    # with empty path/remark (common on Guard/Marzban multi-inbound).
                    if not path and not remark:
                        remark = extract_link_client_id(link)
                    key = (*norm, path, remark)
            if key is None:
                no_fp.append(row)
                continue
            prev = by_fp.get(key)
            if prev is None:
                # Seed panel_ids so later merges keep every source panel.
                pid0 = row.get("panel_id")
                if pid0 is not None and not row.get("panel_ids"):
                    row["panel_ids"] = [int(pid0)]
                by_fp[key] = row
                continue
            new_tag = str(row.get("config_tag") or "").strip()
            old_tag = str(prev.get("config_tag") or "").strip()
            if new_tag and not old_tag:
                prev["config_tag"] = new_tag
                if row.get("group_id") is not None:
                    prev["group_id"] = row.get("group_id")
            new_kind = normalize_order_kind(str(row.get("order_kind") or "other"))
            old_kind = normalize_order_kind(str(prev.get("order_kind") or "other"))
            if new_kind != "other" and old_kind == "other":
                prev["order_kind"] = new_kind
                prev["usage_cost"] = row.get("usage_cost")
                if row.get("group_id") is not None:
                    prev["group_id"] = row.get("group_id")
            # Keep every panel that shared this fingerprint (panel floor needs it)
            merged_pids: list[int] = []
            seen_p: set[int] = set()
            for src in (prev, row):
                for raw_p in (
                    list(src.get("panel_ids") or [])
                    + ([src.get("panel_id")] if src.get("panel_id") is not None else [])
                ):
                    try:
                        pid_i = int(raw_p)
                    except (TypeError, ValueError):
                        continue
                    if pid_i and pid_i not in seen_p:
                        seen_p.add(pid_i)
                        merged_pids.append(pid_i)
            if merged_pids:
                prev["panel_ids"] = merged_pids
                prev["panel_id"] = merged_pids[0]
        rows = list(by_fp.values()) + no_fp

    # Ordering modes:
    #   • manual_lock ON  → admin drag order for the stable head, then rotate
    #     the last 20 from configs not already in that head.
    #   • auto (default)  → 60 مستقیم / 18 تانل / 2 گیمینگ by multi-device
    #     avg ping (+ quality), then 20 leftover that rotate each Update.
    #   • ISP map (mci/irancell/rightel) → same slots, ranked by that ISP's
    #     ping-hub samples, leftover still rotates.
    #   • full_subscription → same curated 100 first, then append the rest.
    _rank_op = to_ping_operator(rank_operator) or None
    _uid = int(getattr(user, "id", 0) or 0)
    _prev_leftover = frozenset()
    if _uid and not include_hidden:
        try:
            _prev_leftover = frozenset(_LAST_LEFTOVER_FPS.get(_uid) or ())
        except Exception:  # noqa: BLE001
            _prev_leftover = frozenset()

    def _link_fp(row: dict) -> str:
        link = str(row.get("link") or "").strip()
        return link.split("#", 1)[0] if link else ""

    from app.services.sub_quality import quality_score, subscription_quality_scores

    scores = {} if include_hidden or is_manual_order_locked() else subscription_quality_scores()

    def _sub_quality(row: dict, operator: str | None = None) -> float:
        link = str(row.get("link") or "")
        measured = quality_score(link, scores)
        return measured if measured is not None else link_avg_ping(link, operator=operator)

    inventory = list(rows)
    head_n = int(DIRECT_SLOT + TUNNEL_SLOT + GAMING_SLOT)
    if is_manual_order_locked():
        rows = sorted(
            rows,
            key=lambda row: link_order_index(str(row.get("link") or "")),
        )
        # Head follows admin drag order; last 20 still rotate to unseen links.
        if not include_hidden:
            rows = pick_random_leftover(
                rows,
                head_n=head_n,
                leftover_n=int(LEFTOVER_SLOT),
                pool_factor=8,
                avoid=_prev_leftover,
                id_of=_link_fp,
            )
    elif _rank_op and has_operator_order_map(_rank_op):
        # Same 60/18/2/20 category layout, ranked by THIS ISP's ping samples
        # (Irancell vs MCI can diverge). Leftover-20 still rotates each Update.
        rows = arrange_subscription_rows(
            rows,
            ping_rank_of=lambda row: _sub_quality(row, operator=_rank_op),
            leftover_random=not include_hidden,
            leftover_avoid=_prev_leftover if not include_hidden else None,
        )
    else:
        rows = arrange_subscription_rows(
            rows,
            # Rank inside slots by stored multi-device average — NOT the
            # admin drag index (that previously made every sub ignore tests).
            ping_rank_of=_sub_quality,
            leftover_random=not include_hidden,
            leftover_avoid=_prev_leftover if not include_hidden else None,
        )

    # Normal clients: curated SUB_MAX_CONFIGS first. Probe/AstraPing keeps the
    # full inventory. full_subscription users keep that curated head, then get
    # every remaining config appended (quality-sorted).
    if not include_hidden:
        max_n = int(SUB_MAX_CONFIGS)
        curated = list(rows[:max_n] if max_n > 0 else rows)
        # Remember this Update's leftover-20 so the next open prefers new links
        if _uid and len(curated) > head_n:
            try:
                _LAST_LEFTOVER_FPS[_uid] = {
                    _link_fp(r) for r in curated[head_n:] if _link_fp(r)
                }
                if len(_LAST_LEFTOVER_FPS) > 8000:
                    for k in list(_LAST_LEFTOVER_FPS.keys())[:2000]:
                        _LAST_LEFTOVER_FPS.pop(k, None)
            except Exception:  # noqa: BLE001
                pass
        if full_sub:
            kept = {_link_fp(r) for r in curated if _link_fp(r)}
            kept_ids = {id(r) for r in curated}

            def _overflow_key(row: dict) -> tuple:
                try:
                    cost = float(row.get("usage_cost"))
                except (TypeError, ValueError):
                    cost = 1e9
                if cost != cost:  # NaN
                    cost = 1e9
                ping = link_avg_ping(
                    str(row.get("link") or ""),
                    operator=_rank_op,
                )
                try:
                    ping_f = float(ping)
                except (TypeError, ValueError):
                    ping_f = 1e18
                if ping_f <= 0 or ping_f >= 1e6:
                    ping_f = 1e18
                return (cost, ping_f, _link_fp(row))

            rest = [
                r
                for r in inventory
                if id(r) not in kept_ids
                and (_link_fp(r) not in kept if _link_fp(r) else True)
            ]
            rest.sort(key=_overflow_key)
            rows = curated + rest
        else:
            rows = curated

    renamed = apply_display_name(
        rows,
        getattr(user, "display_name", None),
        used=used,
        limit=limit,
        username=getattr(user, "username", None),
        user_status=user_status_s,
    )
    return head + notices + renamed


async def expand_subscription_refs_for_accounts(
    accounts: list[PanelAccount],
    *,
    timeout: float = 18.0,
) -> int:
    """Turn PasarGuard/Marzban ``https://…/sub/…`` rows into real share links.

    Sub feed only emits ``vless://`` / ``ss://`` etc. — a bare subscription URL
    never appears for the client. Network I/O runs without holding a DB
    checkout; updates are applied on a fresh short session so long creates
    do not hit «connection is closed» on flush.

    Relative ``/sub/…`` refs need the panel base URL client — bare GET fails.
    """
    from app.adapters.http_utils import (
        expand_subscription_links,
        is_share_link,
        is_subscription_ref,
        make_client,
    )
    from app.core.database import AsyncSessionLocal

    jobs: list[tuple[int, list[str], PanelAccount | None, object | None, str, object]] = []
    for account in accounts:
        if account is None:
            continue
        if account.status not in (
            PanelAccountStatus.active,
            PanelAccountStatus.pending,
            PanelAccountStatus.error,
        ):
            continue
        aid = getattr(account, "id", None)
        if aid is None:
            continue
        links = [str(x).strip() for x in (account.links or []) if x and str(x).strip()]
        if not links or not any(is_subscription_ref(x) for x in links):
            continue
        if any(is_share_link(x) for x in links) and not any(
            is_subscription_ref(x) for x in links
        ):
            continue
        panel = getattr(account, "panel", None)
        uname = (getattr(account, "remote_username", None) or "").strip()
        rid = (
            getattr(account, "remote_id", None)
            or getattr(account, "remote_username", None)
            or uname
            or None
        )
        jobs.append((int(aid), links, account, panel, uname, rid))
    if not jobs:
        return 0

    sem = asyncio.Semaphore(max(8, min(32, len(jobs) + 4)))

    async def _one(
        aid: int,
        refs: list[str],
        panel,
        uname: str,
        rid,
    ) -> tuple[int, list[str]]:
        async with sem:
            shares: list[str] = []
            # 1) Panel-base expand (handles relative /sub and //sub typos)
            if panel is not None and getattr(panel, "base_url", None):
                client = None
                try:
                    client = make_client(
                        panel.base_url,
                        bool((getattr(panel, "meta", None) or {}).get("verify_ssl", False)),
                        timeout=16.0,
                        xhr=False,
                    )
                    shares = await asyncio.wait_for(
                        expand_subscription_links(client, refs),
                        timeout=max(6.0, float(timeout)),
                    )
                except Exception:  # noqa: BLE001
                    shares = []
                finally:
                    if client is not None:
                        try:
                            await client.aclose()
                        except Exception:  # noqa: BLE001
                            pass
            # 2) Adapter get_subscription_links / get_usage (returns AdapterResult)
            if not shares and panel is not None and (uname or rid):
                adapter = None
                try:
                    adapter = get_adapter(panel)
                    try:
                        got = await asyncio.wait_for(
                            adapter.get_usage(  # type: ignore[call-arg]
                                uname or str(rid),
                                rid,
                                expand_links=True,
                            ),
                            timeout=max(8.0, float(timeout)),
                        )
                    except TypeError:
                        got = await asyncio.wait_for(
                            adapter.get_subscription_links(
                                uname or str(rid), rid
                            ),
                            timeout=max(8.0, float(timeout)),
                        )
                    if got is not None and getattr(got, "success", False):
                        shares = [
                            str(x).strip()
                            for x in (getattr(got, "links", None) or [])
                            if x and is_share_link(str(x).strip())
                        ]
                except Exception:  # noqa: BLE001
                    shares = []
                finally:
                    if adapter is not None:
                        close = getattr(adapter, "close", None)
                        if callable(close):
                            try:
                                await close()
                            except Exception:  # noqa: BLE001
                                pass
            # 3) Bare absolute URLs only
            if not shares:
                try:
                    shares = await asyncio.wait_for(
                        expand_subscription_links(None, refs),
                        timeout=max(4.0, float(timeout)),
                    )
                except Exception:  # noqa: BLE001
                    shares = []
            return aid, [x for x in (shares or []) if is_share_link(x)]

    results = await asyncio.gather(
        *[
            _one(aid, refs, panel, uname, rid)
            for aid, refs, _, panel, uname, rid in jobs
        ],
        return_exceptions=True,
    )
    by_id: dict[int, list[str]] = {}
    for item in results:
        if isinstance(item, Exception):
            continue
        aid, shares = item
        if shares:
            by_id[int(aid)] = shares
    if not by_id:
        return 0

    now = datetime.now(timezone.utc)
    # Mirror onto in-memory objects for callers that read links next
    for aid, _refs, acc, *_rest in jobs:
        shares = by_id.get(aid)
        if not shares or acc is None:
            continue
        acc.links = shares
        acc.links_by_group = None
        if acc.status != PanelAccountStatus.active:
            acc.status = PanelAccountStatus.active
            acc.error_message = None
        acc.last_sync_at = now

    updated = 0
    try:
        async with AsyncSessionLocal() as sdb:
            for aid, shares in by_id.items():
                row = await sdb.get(PanelAccount, int(aid))
                if row is None or row.status == PanelAccountStatus.deleted:
                    continue
                row.links = shares
                row.links_by_group = None
                if row.status != PanelAccountStatus.active:
                    row.status = PanelAccountStatus.active
                    row.error_message = None
                row.last_sync_at = now
                updated += 1
            await sdb.commit()
    except Exception:  # noqa: BLE001
        logger.warning("expand_subscription_refs apply failed", exc_info=True)
        return 0
    return updated


async def hydrate_share_links(
    db: AsyncSession,
    user: User,
    *,
    only_account_ids: set[int] | None = None,
    force: bool = False,
) -> int:
    """Fetch share links for incomplete accounts — HTTP in parallel, ORM apply serial.

    Concurrent mutation of the same AsyncSession caused StaleDataError /
    PendingRollbackError (500 on /sub). Network I/O stays parallel; writing
    ``PanelAccount`` fields happens only on the request thread afterward.

    ``only_account_ids`` limits work to those rows (group apply after creating
    one new panel must not wait on every unrelated broken account).
    ``force=True`` re-pulls even when share links already exist — required when
    PasarGuard recreates the remote and UUID changes (dead ping from cache).
    """
    from app.adapters.http_utils import (
        expand_subscription_links,
        is_share_link,
        is_subscription_ref,
        make_client,
        should_replace_share_links,
    )

    def _needs_hydrate(account: PanelAccount) -> bool:
        if account.status not in (
            PanelAccountStatus.active,
            PanelAccountStatus.error,
            PanelAccountStatus.pending,
        ):
            return False
        if only_account_ids is not None and int(account.id) not in only_account_ids:
            return False
        if not account.panel or not _panel_is_active(account.panel):
            return False
        if force:
            return bool(
                (account.remote_username or account.remote_id or user.username or "")
                .strip()
            )
        links = [str(x).strip() for x in (account.links or []) if x and str(x).strip()]
        if any(is_subscription_ref(x) for x in links):
            return True
        if any(is_share_link(x) for x in links):
            if account.status == PanelAccountStatus.error:
                account.status = PanelAccountStatus.active
            return False
        return True

    targets = [a for a in (user.panel_accounts or []) if _needs_hydrate(a)]
    if not targets:
        return 0

    lock = await _lock_for_user(int(user.id))
    async with lock:
        # Re-check after lock — another request may have finished hydrate.
        targets = [a for a in (user.panel_accounts or []) if _needs_hydrate(a)]
        if not targets:
            return 0

        now = datetime.now(timezone.utc)
        sem = asyncio.Semaphore(max(8, min(32, len(targets) + 4)))

        async def _expand_refs(panel, refs: list[str]) -> list[str]:
            client = make_client(
                panel.base_url,
                bool((panel.meta or {}).get("verify_ssl", False)),
                timeout=16.0,
                xhr=False,
            )
            try:
                expanded = await expand_subscription_links(client, refs)
            except Exception:
                expanded = []
            finally:
                await client.aclose()
            return [x for x in (expanded or []) if is_share_link(x)]

        async def _fetch_one(account: PanelAccount) -> dict | None:
            """Pure network fetch — never touch ORM attributes."""
            async with sem:
                panel = account.panel
                aid = int(account.id)
                stored = [
                    str(x).strip()
                    for x in (account.links or [])
                    if x and str(x).strip()
                ]
                before_shares = [x for x in stored if is_share_link(x)]
                before_n = len(before_shares)
                uname = (account.remote_username or user.username or "").strip()
                rid = account.remote_id or account.remote_username or uname or None
                adapter = None
                try:
                    if any(is_subscription_ref(x) for x in stored) and not force:
                        try:
                            shares = await asyncio.wait_for(
                                _expand_refs(panel, stored), timeout=15.0
                            )
                        except Exception:
                            shares = []
                        if shares and should_replace_share_links(before_shares, shares):
                            return {
                                "account_id": aid,
                                "links": shares,
                                "shares": True,
                            }

                    adapter = get_adapter(panel)
                    try:
                        coro = adapter.get_usage(uname, rid, expand_links=True)  # type: ignore[call-arg]
                    except TypeError:
                        coro = adapter.get_usage(uname, rid)
                    res = await asyncio.wait_for(coro, timeout=10.0)
                    if not res or not res.success:
                        return None

                    raw_links = [
                        str(x).strip()
                        for x in (res.links or [])
                        if x and str(x).strip()
                    ]
                    shares = [x for x in raw_links if is_share_link(x)]
                    if any(is_subscription_ref(x) for x in raw_links):
                        try:
                            expanded = await asyncio.wait_for(
                                _expand_refs(panel, raw_links), timeout=15.0
                            )
                        except Exception:
                            expanded = []
                        if expanded and len(expanded) >= len(shares):
                            shares = expanded

                    out_links: list[str] | None = None
                    if shares and should_replace_share_links(before_shares, shares):
                        out_links = shares
                    elif shares and not before_shares:
                        out_links = shares
                    elif raw_links and not before_shares:
                        out_links = raw_links
                    elif before_shares and not force:
                        return None
                    elif shares:
                        out_links = shares
                    else:
                        return None

                    return {
                        "account_id": aid,
                        "links": out_links,
                        "shares": bool(shares),
                        "remote_username": res.remote_username or uname,
                        "remote_id": res.remote_id,
                        "uuid": res.uuid,
                        "used_traffic": int(
                            res.used_traffic or account.used_traffic or 0
                        ),
                    }
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "hydrate links failed user=%s panel=%s: %s",
                        user.username,
                        account.panel_id,
                        _exc_msg(exc),
                    )
                    return None
                finally:
                    if adapter is not None:
                        close = getattr(adapter, "close", None)
                        if callable(close):
                            try:
                                await close()
                            except Exception:  # noqa: BLE001
                                pass

        async def _fetch_bounded(account: PanelAccount) -> dict | None:
            try:
                return await asyncio.wait_for(_fetch_one(account), timeout=16.0)
            except Exception:
                return None

        raw_results = await asyncio.gather(
            *[_fetch_bounded(a) for a in targets],
            return_exceptions=True,
        )

        by_id = {int(a.id): a for a in targets}
        updated = 0
        for item in raw_results:
            if not isinstance(item, dict) or not item.get("links"):
                continue
            account = by_id.get(int(item["account_id"]))
            if account is None:
                continue
            account.links = list(item["links"])
            account.links_by_group = None
            account.status = PanelAccountStatus.active
            account.error_message = None
            account.last_sync_at = now
            if item.get("remote_username"):
                account.remote_username = item["remote_username"]
            if item.get("remote_id"):
                account.remote_id = item["remote_id"]
            if item.get("uuid"):
                account.uuid = item["uuid"]
            if item.get("used_traffic") is not None:
                account.used_traffic = max(int(account.used_traffic or 0), int(item["used_traffic"]))
            panel = account.panel
            if panel is not None:
                panel.last_ok_at = now
            updated += 1

        if updated:
            try:
                await db.flush()
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "hydrate flush failed user=%s: %s", user.username, _exc_msg(exc)
                )
                try:
                    await db.rollback()
                except Exception:  # noqa: BLE001
                    pass
                # Re-load is caller's job; report 0 so we don't commit a dead session
                return 0

        logger.info(
            "hydrate user=%s targets=%s updated=%s remaining=%s",
            user.username,
            len(targets),
            updated,
            len([a for a in (user.panel_accounts or []) if _needs_hydrate(a)]),
        )
        return updated


async def hydrate_share_links_pool_safe(
    user_id: int, *, force: bool = False
) -> int:
    """Hydrate share links without holding a pool connection during remote HTTP.

    Snapshot account/panel jobs in a short session, close it, fetch in parallel,
    then apply updates in a new short session. Never deletes rows.
    ``force=True`` re-pulls every active remote so dead UUID caches are replaced.
    """
    from app.adapters.http_utils import (
        expand_subscription_links,
        is_share_link,
        is_subscription_ref,
        make_client,
        should_replace_share_links,
    )
    from app.api.subscription import invalidate_user_feed_cache
    from app.core.database import AsyncSessionLocal

    jobs: list[dict] = []
    username = ""
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(User)
            .where(User.id == int(user_id))
            .options(
                selectinload(User.panel_accounts).selectinload(PanelAccount.panel),
            )
        )
        user = result.scalar_one_or_none()
        if user is None:
            return 0
        username = str(user.username or "")

        def _needs(account: PanelAccount) -> bool:
            if account.status not in (
                PanelAccountStatus.active,
                PanelAccountStatus.error,
                PanelAccountStatus.pending,
            ):
                return False
            if not account.panel or not _panel_is_active(account.panel):
                return False
            if force:
                return bool(
                    (
                        account.remote_username
                        or account.remote_id
                        or username
                        or ""
                    ).strip()
                )
            links = [
                str(x).strip() for x in (account.links or []) if x and str(x).strip()
            ]
            if any(is_subscription_ref(x) for x in links):
                return True
            if any(is_share_link(x) for x in links):
                return False
            return True

        for account in user.panel_accounts or []:
            if not _needs(account):
                continue
            panel = account.panel
            if panel is None:
                continue
            stored = [
                str(x).strip() for x in (account.links or []) if x and str(x).strip()
            ]
            jobs.append(
                {
                    "account_id": int(account.id),
                    "panel": _freeze_panel_for_bg(panel),
                    "stored": stored,
                    "uname": (account.remote_username or username or "").strip(),
                    "rid": account.remote_id
                    or account.remote_username
                    or (account.remote_username or username or None),
                    "prev_used": int(account.used_traffic or 0),
                }
            )
        await db.commit()

    if not jobs:
        return 0

    lock = await _lock_for_user(int(user_id))
    async with lock:
        sem = asyncio.Semaphore(max(4, min(12, len(jobs) + 2)))

        async def _expand_refs(panel, refs: list[str]) -> list[str]:
            client = make_client(
                panel.base_url,
                bool((panel.meta or {}).get("verify_ssl", False)),
                timeout=16.0,
                xhr=False,
            )
            try:
                expanded = await expand_subscription_links(client, refs)
            except Exception:
                expanded = []
            finally:
                await client.aclose()
            return [x for x in (expanded or []) if is_share_link(x)]

        async def _adapter_sub_links(panel, uname: str, rid) -> list[str]:
            """Pull share URIs via adapter (get_usage expands /sub on panel client)."""
            adapter = None
            try:
                adapter = get_adapter(panel)
                try:
                    got = await asyncio.wait_for(
                        adapter.get_usage(  # type: ignore[call-arg]
                            uname or str(rid or ""),
                            rid,
                            expand_links=True,
                        ),
                        timeout=16.0,
                    )
                except TypeError:
                    getter = getattr(adapter, "get_subscription_links", None)
                    if not callable(getter):
                        return []
                    got = await asyncio.wait_for(
                        getter(uname or str(rid or ""), rid),
                        timeout=16.0,
                    )
                if got is None or not getattr(got, "success", False):
                    return []
                return [
                    str(x).strip()
                    for x in (getattr(got, "links", None) or [])
                    if x and is_share_link(str(x).strip())
                ]
            except Exception:
                return []
            finally:
                if adapter is not None:
                    close = getattr(adapter, "close", None)
                    if callable(close):
                        try:
                            await close()
                        except Exception:  # noqa: BLE001
                            pass

        async def _fetch_one(job: dict) -> dict | None:
            async with sem:
                panel = job["panel"]
                aid = int(job["account_id"])
                stored = list(job["stored"] or [])
                before_shares = [x for x in stored if is_share_link(x)]
                before_n = len(before_shares)
                uname = job["uname"]
                rid = job["rid"]
                adapter = None
                try:
                    from app.core.panel_circuit import panel_circuit_open

                    pid_h = int(getattr(panel, "id", 0) or 0)
                    # Still try /sub expand even if circuit is open — HTTP
                    # subscription fetch is cheap and often works when create
                    # stampeded the circuit breaker.
                    circuit_open = bool(pid_h and panel_circuit_open(pid_h))

                    # 1) HTTP expand of stored /sub refs via panel base URL
                    #    (relative /sub + //sub typos). Proven path for PasarGuard.
                    #    Skip when force — stale /sub can expand into the old UUID set.
                    if any(is_subscription_ref(x) for x in stored) and not force:
                        try:
                            shares = await asyncio.wait_for(
                                _expand_refs(panel, stored), timeout=18.0
                            )
                        except Exception:
                            shares = []
                        if shares and should_replace_share_links(before_shares, shares):
                            return {
                                "account_id": aid,
                                "links": shares,
                                "shares": True,
                                "remote_username": uname,
                                "remote_id": rid,
                                "uuid": None,
                                "used_traffic": int(job["prev_used"] or 0),
                            }

                    # 2) Adapter get_usage / links API (also expands on panel client)
                    shares = await _adapter_sub_links(panel, uname, rid)
                    if shares and should_replace_share_links(before_shares, shares):
                        return {
                            "account_id": aid,
                            "links": shares,
                            "shares": True,
                            "remote_username": uname,
                            "remote_id": rid,
                            "uuid": None,
                            "used_traffic": int(job["prev_used"] or 0),
                        }

                    if circuit_open:
                        return None

                    adapter = get_adapter(panel)
                    try:
                        coro = adapter.get_usage(uname, rid, expand_links=True)  # type: ignore[call-arg]
                    except TypeError:
                        coro = adapter.get_usage(uname, rid)
                    res = await asyncio.wait_for(coro, timeout=12.0)
                    if not res or not res.success:
                        return None

                    raw_links = [
                        str(x).strip()
                        for x in (res.links or [])
                        if x and str(x).strip()
                    ]
                    shares = [x for x in raw_links if is_share_link(x)]
                    if any(is_subscription_ref(x) for x in raw_links):
                        try:
                            expanded = await asyncio.wait_for(
                                _expand_refs(panel, raw_links), timeout=18.0
                            )
                        except Exception:
                            expanded = []
                        if expanded and (
                            not shares
                            or should_replace_share_links(shares, expanded)
                        ):
                            shares = expanded
                    if not shares:
                        shares = await _adapter_sub_links(panel, uname, rid)

                    out_links: list[str] | None = None
                    if shares and should_replace_share_links(before_shares, shares):
                        out_links = shares
                    elif shares and not before_shares:
                        out_links = shares
                    elif raw_links and not before_shares:
                        out_links = raw_links
                    elif before_shares and not force:
                        return None
                    elif shares:
                        out_links = shares
                    else:
                        return None

                    return {
                        "account_id": aid,
                        "links": out_links,
                        "shares": bool(shares),
                        "remote_username": res.remote_username or uname,
                        "remote_id": res.remote_id,
                        "uuid": res.uuid,
                        "used_traffic": int(
                            res.used_traffic or job["prev_used"] or 0
                        ),
                    }
                except Exception as exc:  # noqa: BLE001
                    msg = _exc_msg(exc)
                    if "Timeout" in msg or isinstance(exc, asyncio.TimeoutError):
                        try:
                            from app.core.panel_circuit import note_panel_timeout

                            note_panel_timeout(
                                int(getattr(panel, "id", 0) or 0),
                                reason=msg,
                            )
                        except Exception:  # noqa: BLE001
                            pass
                    logger.warning(
                        "hydrate pool-safe failed user=%s panel=%s: %s",
                        username,
                        getattr(panel, "id", "?"),
                        msg,
                    )
                    return None
                finally:
                    if adapter is not None:
                        close = getattr(adapter, "close", None)
                        if callable(close):
                            try:
                                await close()
                            except Exception:  # noqa: BLE001
                                pass

        raw_results = await asyncio.gather(
            *[
                asyncio.wait_for(_fetch_one(j), timeout=45.0)
                for j in jobs
            ],
            return_exceptions=True,
        )

        updates = [x for x in raw_results if isinstance(x, dict) and x.get("links")]
        if not updates:
            return 0

        async with AsyncSessionLocal() as db:
            result = await db.execute(
                select(User)
                .where(User.id == int(user_id))
                .options(
                    selectinload(User.panel_accounts).selectinload(PanelAccount.panel),
                )
            )
            user = result.scalar_one_or_none()
            if user is None:
                return 0
            by_id = {int(a.id): a for a in (user.panel_accounts or [])}
            now = datetime.now(timezone.utc)
            updated = 0
            for item in updates:
                account = by_id.get(int(item["account_id"]))
                if account is None:
                    continue
                account.links = list(item["links"])
                account.links_by_group = None
                account.status = PanelAccountStatus.active
                account.error_message = None
                account.last_sync_at = now
                if item.get("remote_username"):
                    account.remote_username = item["remote_username"]
                if item.get("remote_id"):
                    account.remote_id = item["remote_id"]
                if item.get("uuid"):
                    account.uuid = item["uuid"]
                if item.get("used_traffic") is not None:
                    account.used_traffic = max(int(account.used_traffic or 0), int(item["used_traffic"]))
                if account.panel is not None:
                    account.panel.last_ok_at = now
                updated += 1
            if updated:
                await db.commit()
                try:
                    invalidate_user_feed_cache(int(user_id))
                except Exception:  # noqa: BLE001
                    pass
            logger.info(
                "hydrate pool-safe user_id=%s jobs=%s updated=%s",
                user_id,
                len(jobs),
                updated,
            )
            return updated


async def usage_breakdown_for_user(db: AsyncSession, user: User) -> list[dict]:
    """Per-panel raw usage with live coefficient → weighted (admin / internal)."""
    accounts = list(user.panel_accounts or [])
    account_coeffs = await account_coefficients_for_user(db, user, accounts)
    _sync_account_coeff_periods(accounts, account_coeffs)
    user_limit = int(user.data_limit or 0)
    weighted_total = await _weighted_total(accounts, account_coeffs)
    active_panel_n = max(
        1,
        len(
            {
                int(a.panel_id)
                for a in accounts
                if a.status
                in (PanelAccountStatus.active, PanelAccountStatus.error)
            }
        ),
    )
    rows: list[dict] = []
    for account in accounts:
        if account.status not in (
            PanelAccountStatus.active,
            PanelAccountStatus.error,
        ):
            continue
        panel = account.__dict__.get("panel")
        name = getattr(panel, "name", None) if panel is not None else None
        label = name or f"پنل #{account.panel_id}"
        raw = int(account.used_traffic or 0)
        coeff = _norm_coeff(account_coeffs.get(account.id, 1.0))
        weighted = account_weighted_usage(account, coeff)
        remote_limit = remote_data_limit_bytes(
            user_limit,
            {"coefficient": coeff},
            used_weighted_total=weighted_total,
            used_raw_on_panel=raw,
            active_panel_count=active_panel_n,
        )
        n_links = len([x for x in (account.links or []) if x])
        rows.append(
            {
                "panel": label,
                "panel_id": account.panel_id,
                "group_id": int(getattr(account, "group_id", 0) or 0) or None,
                "raw": raw,
                "coefficient": coeff,
                "weighted": weighted,
                "remote_limit": remote_limit,
                "configs": n_links,
            }
        )
    rows.sort(key=lambda r: r["weighted"], reverse=True)
    return rows


async def panel_coefficients_for_user(db: AsyncSession, user: User) -> dict[int, float]:
    """Legacy map panel_id → max coefficient (UI fallback only).

    Prefer ``account_coefficients_for_user`` — max was the shared-panel bug.
    """
    ug = await db.execute(select(UserGroup.group_id).where(UserGroup.user_id == user.id))
    group_ids = [row[0] for row in ug.all()]
    if not group_ids:
        return {}
    result = await db.execute(select(GroupPanel).where(GroupPanel.group_id.in_(group_ids)))
    coeffs: dict[int, float] = {}
    for link in result.scalars().all():
        c = coefficient_from_config(link.config if isinstance(link.config, dict) else {})
        prev = coeffs.get(link.panel_id)
        coeffs[link.panel_id] = max(prev, c) if prev is not None else c
    return coeffs


async def claim_coefficients_for_user(
    db: AsyncSession, user: User
) -> dict[tuple[int, int], float]:
    """Map (panel_id, group_id) → coefficient from GroupPanel.config."""
    ug = await db.execute(select(UserGroup.group_id).where(UserGroup.user_id == user.id))
    group_ids = [row[0] for row in ug.all()]
    if not group_ids:
        return {}
    result = await db.execute(select(GroupPanel).where(GroupPanel.group_id.in_(group_ids)))
    out: dict[tuple[int, int], float] = {}
    for link in result.scalars().all():
        out[(int(link.panel_id), int(link.group_id))] = coefficient_from_config(
            link.config if isinstance(link.config, dict) else {}
        )
    return out


async def account_coefficients_for_user(
    db: AsyncSession,
    user: User,
    accounts: list[PanelAccount] | None = None,
) -> dict[int, float]:
    """Map PanelAccount.id → that account's group×panel coefficient.

    Formula: used_astra = Σ account.raw × account_coefficients[account.id]
    """
    claims = await claim_coefficients_for_user(db, user)
    panel_max = await panel_coefficients_for_user(db, user)
    if accounts is None:
        result = await db.execute(
            select(PanelAccount).where(PanelAccount.user_id == user.id)
        )
        accounts = list(result.scalars().all())
    out: dict[int, float] = {}
    for account in accounts:
        gid = getattr(account, "group_id", None)
        if gid is not None:
            out[account.id] = _norm_coeff(
                claims.get((int(account.panel_id), int(gid)), 1.0)
            )
        else:
            # Legacy merged row: fall back to panel max until split on next provision
            out[account.id] = _norm_coeff(panel_max.get(int(account.panel_id), 1.0))
    return out


async def device_limit_for_user(db: AsyncSession, user: User) -> int:
    """Max simultaneous devices/IPs from group panel configs (0 = unlimited / unset)."""
    ug = await db.execute(select(UserGroup.group_id).where(UserGroup.user_id == user.id))
    group_ids = [row[0] for row in ug.all()]
    if not group_ids:
        return 0
    result = await db.execute(select(GroupPanel).where(GroupPanel.group_id.in_(group_ids)))
    best = 0
    for link in result.scalars().all():
        cfg = link.config or {}
        raw = cfg.get("limit_ip", cfg.get("ip_limit", 0))
        try:
            n = int(raw or 0)
        except (TypeError, ValueError):
            n = 0
        if n > best:
            best = n
    return best


def _sync_account_coeff_periods(
    accounts: list[PanelAccount], account_coeffs: dict[int, float]
) -> bool:
    """Apply current group coefficients to account periods. True if any changed."""
    changed = False
    for account in accounts:
        if account.status not in (
            PanelAccountStatus.active,
            PanelAccountStatus.error,
            PanelAccountStatus.pending,
        ):
            continue
        coeff = _norm_coeff(account_coeffs.get(account.id, 1.0))
        if apply_coefficient_period(account, coeff):
            changed = True
    return changed


def _account_counts_toward_usage(account: PanelAccount) -> bool:
    """Live / error always; pending only when it already holds a real meter."""
    st = account.status
    if st in (PanelAccountStatus.active, PanelAccountStatus.error):
        return True
    if st == PanelAccountStatus.pending and int(account.used_traffic or 0) > 0:
        return True
    return False


def _live_remote_keys(accounts: list[PanelAccount]) -> set[tuple[int, str]]:
    """(panel_id, remote_username|remote_id) for accounts that own a live meter."""
    keys: set[tuple[int, str]] = set()
    for account in accounts:
        if not _account_counts_toward_usage(account):
            continue
        pid = int(account.panel_id)
        for raw_name in (
            (account.remote_username or "").strip().lower(),
            (account.remote_id or "").strip().lower(),
        ):
            if raw_name:
                keys.add((pid, raw_name))
    return keys


def _canonical_remote_key(account: PanelAccount) -> str | None:
    """Prefer remote_username; fall back to remote_id. None = unique by acc id."""
    name = (account.remote_username or "").strip().lower()
    if name:
        return name
    rid = (account.remote_id or "").strip().lower()
    if rid and not rid.startswith("{"):
        return rid
    return None


def _usage_status_rank(status: object) -> int:
    st = getattr(status, "value", status)
    if st == PanelAccountStatus.active.value or st == PanelAccountStatus.active:
        return 3
    if st == PanelAccountStatus.error.value or st == PanelAccountStatus.error:
        return 2
    if st == PanelAccountStatus.pending.value or st == PanelAccountStatus.pending:
        return 1
    return 0


def _dedupe_accounts_for_weighted(
    accounts: list[PanelAccount],
) -> list[PanelAccount]:
    """One row per (panel_id, canonical_remote) for usage summation.

    When several group rows share the same remote meter, keep the single best
    row (highest used_traffic, then coeff, then status) so identical remotes
    are never summed N times.
    """
    best: dict[tuple[int, str], PanelAccount] = {}
    passthrough: list[PanelAccount] = []
    for account in accounts:
        if not _account_counts_toward_usage(account):
            # deleted / empty pending handled by caller separately
            passthrough.append(account)
            continue
        key_name = _canonical_remote_key(account)
        if not key_name:
            passthrough.append(account)
            continue
        key = (int(account.panel_id), key_name)
        prev = best.get(key)
        if prev is None:
            best[key] = account
            continue
        a_raw = int(account.used_traffic or 0)
        b_raw = int(prev.used_traffic or 0)
        if a_raw > b_raw:
            best[key] = account
            continue
        if a_raw < b_raw:
            continue
        a_c = float(getattr(account, "applied_coefficient", None) or 1.0)
        b_c = float(getattr(prev, "applied_coefficient", None) or 1.0)
        if a_c > b_c:
            best[key] = account
            continue
        if a_c < b_c:
            continue
        if _usage_status_rank(account.status) > _usage_status_rank(prev.status):
            best[key] = account
    return list(best.values()) + [
        a for a in passthrough if a.status == PanelAccountStatus.deleted
    ]


def _deleted_usage_superseded(
    account: PanelAccount, live_keys: set[tuple[int, str]]
) -> bool:
    """True when a live account already owns this remote counter.

    Group/panel reshuffles mark the old row ``deleted`` but keep ``used_traffic``.
    A new active row then re-pulls the same remote meter → without this check
    Astra would count the same bytes twice on the users page.
    """
    pid = int(account.panel_id)
    for raw_name in (
        (account.remote_username or "").strip().lower(),
        (account.remote_id or "").strip().lower(),
    ):
        if raw_name and (pid, raw_name) in live_keys:
            return True
    return False


def _account_remote_keys(account: PanelAccount) -> set[tuple[int, str]]:
    """(panel_id, remote username|id) keys for one account (may be empty)."""
    keys: set[tuple[int, str]] = set()
    pid = int(account.panel_id)
    for raw_name in (
        (account.remote_username or "").strip().lower(),
        (account.remote_id or "").strip().lower(),
    ):
        if raw_name:
            keys.add((pid, raw_name))
    return keys


def _live_raw_for_deleted(
    account: PanelAccount, accounts: list[PanelAccount]
) -> int:
    """Max raw on live twins that share this deleted row's remote identity."""
    keys = _account_remote_keys(account)
    if not keys:
        return 0
    best = 0
    for other in accounts:
        if not _account_counts_toward_usage(other):
            continue
        if int(other.panel_id) != int(account.panel_id):
            continue
        if keys & _account_remote_keys(other):
            best = max(best, int(other.used_traffic or 0))
    return best


async def _weighted_total(
    accounts: list[PanelAccount], account_coeffs: dict[int, float]
) -> int:
    """Σ (raw_i × coeff_of_account_i's group), deduped by remote identity.

    Multiple group rows sharing the same ``(panel_id, remote)`` count once
    (best meter). Pending rows with ``used_traffic > 0`` are included so
    provision lag does not hide real consumption. Deleted remotes still count
    when nothing replaced them; a live twin only contributes the gap.
    """
    _sync_account_coeff_periods(accounts, account_coeffs)
    live_keys = _live_remote_keys(accounts)
    deduped = _dedupe_accounts_for_weighted(accounts)
    total = 0
    for account in deduped:
        if _account_counts_toward_usage(account):
            coeff = _norm_coeff(account_coeffs.get(account.id, 1.0))
            total += account_weighted_usage(account, coeff)
            continue
        if account.status != PanelAccountStatus.deleted:
            continue
        raw = int(account.used_traffic or 0)
        if raw <= 0:
            continue
        stored = getattr(account, "applied_coefficient", None)
        coeff = _norm_coeff(
            stored if stored is not None else account_coeffs.get(account.id, 1.0)
        )
        if _deleted_usage_superseded(account, live_keys):
            # Live twin exists — only count bytes the live meter does not hold yet
            # (re-provision after remote wipe must not refund the deleted peak).
            live_raw = _live_raw_for_deleted(account, accounts)
            gap = raw - live_raw
            if gap <= 0:
                continue
            total += quota_math.weighted_bytes(gap, coeff)
            continue
        total += account_weighted_usage(account, coeff)
    return total


def _weighted_total_from_stored(accounts: list[PanelAccount]) -> int:
    """Fast Σ(raw×stored coeff) with no GroupPanel SQL — for quota-watch scans."""
    live_keys = _live_remote_keys(accounts)
    deduped = _dedupe_accounts_for_weighted(accounts)
    total = 0
    for account in deduped:
        if _account_counts_toward_usage(account):
            coeff = _norm_coeff(getattr(account, "applied_coefficient", None) or 1.0)
            total += account_weighted_usage(account, coeff)
            continue
        if account.status != PanelAccountStatus.deleted:
            continue
        raw = int(account.used_traffic or 0)
        if raw <= 0:
            continue
        coeff = _norm_coeff(getattr(account, "applied_coefficient", None) or 1.0)
        if _deleted_usage_superseded(account, live_keys):
            live_raw = _live_raw_for_deleted(account, accounts)
            gap = raw - live_raw
            if gap <= 0:
                continue
            total += quota_math.weighted_bytes(gap, coeff)
            continue
        total += account_weighted_usage(account, coeff)
    return total


# Users who just opened /sub — quota watch pulls these first so «مصرف» moves live.
_LIVE_USAGE_PRIORITY: dict[int, float] = {}
# Last leftover-20 link fingerprints per user — next Update prefers new tails.
_LAST_LEFTOVER_FPS: dict[int, set[str]] = {}
# Cap concurrent usage pulls that hold a DB session across remote HTTP.
# Without this, dozens of bg/quota/admin pulls exhausted the pool and
# left sub «مصرف» stuck while the user was downloading.
# Cap concurrent remote usage pulls that hold ORM work. Was 2 — under /sub
# stampede each pull kept a pool connection open during remote HTTP and
# starved the panel with QueuePool TimeoutError → «Temporarily unavailable».
# Cap concurrent usage pulls so interactive /sub + admin keep DB headroom.
# Keep well under DB_POOL_SIZE — /api/users board must stay responsive.
# 4 is enough with Worker offload; 8 stampeded QueuePool after restart.
# Fleet sync can include slow quota writes. Reserve pull capacity for open subs.
_USAGE_SYNC_GATE = asyncio.Semaphore(3)
_SUB_DIRECT_BACKOFF: dict[int, float] = {}
_USAGE_PULL_GATE = asyncio.Semaphore(4)
# Per-user 5s single-flight: concurrent /sub + admin views coalesce.
_USAGE_FLIGHT: dict[int, asyncio.Future] = {}
_USAGE_FLIGHT_TS: dict[int, float] = {}
_USAGE_FLIGHT_TTL = 5.0


def mark_live_usage_priority(user_id: int) -> None:
    """Prefer this user on the next quota-watch remote pull wave."""
    uid = int(user_id)
    now = time.monotonic()
    _LIVE_USAGE_PRIORITY[uid] = now
    if len(_LIVE_USAGE_PRIORITY) > 4000:
        cutoff = now - 300.0
        for k, ts in list(_LIVE_USAGE_PRIORITY.items()):
            if ts < cutoff:
                _LIVE_USAGE_PRIORITY.pop(k, None)


def take_live_usage_priority(max_age_sec: float = 180.0, limit: int = 24) -> list[int]:
    """Newest live-sub users first (for quota-watch remote pulls)."""
    now = time.monotonic()
    items = [
        (uid, ts)
        for uid, ts in _LIVE_USAGE_PRIORITY.items()
        if now - float(ts) <= max_age_sec
    ]
    items.sort(key=lambda x: x[1], reverse=True)
    return [uid for uid, _ in items[: max(1, int(limit))]]


async def recount_user_used_traffic(
    db: AsyncSession,
    user: User,
    accounts: list[PanelAccount] | None = None,
    *,
    allow_shrink: bool = False,
    account_coeffs: dict[int, float] | None = None,
) -> int:
    """Recompute ``user.used_traffic`` from current panel accounts (no remote I/O).

    By default never shrinks below the previous total — panel/config removal
    must not refund. Pass ``allow_shrink=True`` only for inflation reconcile
    (stored used ≫ Σ weighted meters). Deleted meters that a live twin fully
    absorbs may be cleared; partial gaps stay.
    """
    if accounts is None:
        # Sequential loads only — selectinload races asyncpg under concurrency.
        from sqlalchemy.orm.attributes import set_committed_value

        accounts = list(
            (
                await db.execute(
                    select(PanelAccount).where(
                        PanelAccount.user_id == user.id
                    )
                )
            )
            .scalars()
            .all()
        )
        if accounts:
            panel_ids = list({int(a.panel_id) for a in accounts if a.panel_id})
            panels_by_id: dict[int, Panel] = {}
            if panel_ids:
                for p in (
                    await db.execute(select(Panel).where(Panel.id.in_(panel_ids)))
                ).scalars().all():
                    panels_by_id[int(p.id)] = p
            for acc in accounts:
                panel = panels_by_id.get(int(acc.panel_id))
                if panel is not None:
                    set_committed_value(acc, "panel", panel)

    # Only clear deleted meters when a live twin already holds ≥ those bytes.
    # Never wipe a deleted peak just because a fresh live row exists at 0.
    live_keys = _live_remote_keys(accounts)
    if allow_shrink:
        # Inflation reconcile must match what the UI/fleet meters show (live
        # active/error rows). Deleted banks were keeping used_traffic hundreds
        # of GB above Σ live meters and blocking shrink forever.
        for account in accounts:
            if account.status == PanelAccountStatus.deleted and int(
                account.used_traffic or 0
            ) > 0:
                account.used_traffic = 0
                if hasattr(account, "last_remote_raw"):
                    account.last_remote_raw = 0
            # Foreign sticky remotes (shared ``sus`` etc.) must not keep charging.
            rem = (account.remote_username or "").strip()
            if rem and not remote_belongs_to_astra_user(user.username, rem):
                account.used_traffic = 0
                if hasattr(account, "last_remote_raw"):
                    account.last_remote_raw = 0
    else:
        for account in accounts:
            if account.status != PanelAccountStatus.deleted:
                continue
            raw = int(account.used_traffic or 0)
            if raw <= 0:
                continue
            if not _deleted_usage_superseded(account, live_keys):
                continue
            if _live_raw_for_deleted(account, accounts) >= raw:
                account.used_traffic = 0
    # Never let foreign remotes enter the weighted sum (even without shrink).
    sum_accounts = [
        a
        for a in accounts
        if not (
            (a.remote_username or "").strip()
            and not remote_belongs_to_astra_user(
                user.username, (a.remote_username or "").strip()
            )
        )
    ]
    if account_coeffs is None:
        account_coeffs = await account_coefficients_for_user(db, user, accounts)
    total = await _weighted_total(sum_accounts, account_coeffs)
    return _assign_user_used_traffic(user, total, allow_shrink=allow_shrink)


async def recount_user_usage_pool_safe(user_id: int) -> int:
    """DB-only weighted recount + quota in its own session (no remote HTTP).

    Use when panel_accounts already have fresh raw meters (bulk/hot) but
    ``users.used_traffic`` lagged at 0 due to cancelled pull / PendingRollback.
    """
    from app.core.database import AsyncSessionLocal

    uid = int(user_id)
    for attempt in range(2):
        try:
            async with AsyncSessionLocal() as db:
                # Sequential loads only — never selectinload here: under
                # concurrent gather it still races asyncpg on some drivers.
                from sqlalchemy.orm.attributes import set_committed_value

                user = (
                    await db.execute(select(User).where(User.id == uid))
                ).scalar_one_or_none()
                if user is None:
                    return -1
                accounts = list(
                    (
                        await db.execute(
                            select(PanelAccount).where(
                                PanelAccount.user_id == uid
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                if accounts:
                    panel_ids = list(
                        {int(a.panel_id) for a in accounts if a.panel_id}
                    )
                    panels_by_id: dict[int, Panel] = {}
                    if panel_ids:
                        for p in (
                            await db.execute(
                                select(Panel).where(Panel.id.in_(panel_ids))
                            )
                        ).scalars().all():
                            panels_by_id[int(p.id)] = p
                    for acc in accounts:
                        panel = panels_by_id.get(int(acc.panel_id))
                        if panel is not None:
                            set_committed_value(acc, "panel", panel)
                set_committed_value(user, "panel_accounts", accounts)
                # Absolute meters on panel_accounts — always match users.used
                # to Σ weighted (stops 836↔841 sticky/partial flicker).
                total = await recount_user_used_traffic(
                    db, user, accounts, allow_shrink=False
                )
                await activate_on_hold_if_used(db, user)
                await enforce_user_quota(db, user)
                await db.commit()
                return int(total)
        except Exception:  # noqa: BLE001
            logger.warning(
                "recount_user_usage_pool_safe user_id=%s attempt=%s",
                uid,
                attempt,
                exc_info=True,
            )
            if attempt >= 1:
                return -1
            await asyncio.sleep(0.15)
    return -1


async def reconcile_user_usage_if_inflated(
    user_id: int,
    *,
    gap_bytes: int = 50 * 1024 * 1024,
) -> int | None:
    """If ``users.used_traffic`` ≫ Σ live weighted meters, shrink + re-quota.

    Returns the corrected total, or ``None`` when no shrink was needed / safe.
    Used by admin «چک مصرف» so false اتمام حجم is not sticky.
    """
    from app.core.database import AsyncSessionLocal
    from app.services.panel_usage_bulk import QUOTA_FROZEN_MARK

    uid = int(user_id)
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(User)
            .where(User.id == uid)
            .options(
                selectinload(User.panel_accounts).selectinload(PanelAccount.panel),
                selectinload(User.groups),
            )
        )
        user = result.scalar_one_or_none()
        if user is None:
            return None
        accounts = list(user.panel_accounts or [])
        coeffs = await account_coefficients_for_user(db, user, accounts)
        truth = int(await _weighted_total(accounts, coeffs))
        stored = int(user.used_traffic or 0)
        if stored <= truth + max(0, int(gap_bytes)):
            return None
        before_status = user.status
        after = await recount_user_used_traffic(
            db, user, accounts, allow_shrink=False
        )
        changed = await enforce_user_quota(db, user)
        if user.status == UserStatus.active:
            for acc in accounts:
                if (acc.error_message or "") == QUOTA_FROZEN_MARK:
                    acc.error_message = None
            try:
                from app.services.worker_commands import clear_kill_cooldown

                clear_kill_cooldown(uid)
            except Exception:  # noqa: BLE001
                pass
        await db.commit()
        logger.info(
            "reconcile_user_usage_if_inflated user_id=%s %s→%s status=%s→%s",
            uid,
            stored,
            after,
            getattr(before_status, "value", before_status),
            getattr(user.status, "value", user.status),
        )
        # limited→active: remotes must be re-enabled
        if changed and user.status == UserStatus.active:

            async def _unfreeze() -> None:
                from app.core.database import AsyncSessionLocal as _SL

                try:
                    async with _SL() as sdb:
                        u2 = (
                            await sdb.execute(
                                select(User)
                                .where(User.id == uid)
                                .options(
                                    selectinload(User.panel_accounts).selectinload(
                                        PanelAccount.panel
                                    ),
                                    selectinload(User.groups),
                                )
                            )
                        ).scalar_one_or_none()
                        if u2 is None:
                            return
                        await sync_modify_user(
                            sdb,
                            u2,
                            skip_nginx_sync=True,
                            freeze_fast=False,
                            remote_timeout=14,
                        )
                        await sdb.commit()
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "unfreeze after inflate reconcile failed user_id=%s",
                        uid,
                        exc_info=True,
                    )

            try:
                asyncio.create_task(_unfreeze())
            except Exception:  # noqa: BLE001
                logger.warning(
                    "schedule unfreeze after inflate reconcile failed user_id=%s",
                    uid,
                    exc_info=True,
                )
        return int(after)


async def recount_users_used_traffic_batch(
    db: AsyncSession,
    users: list[User],
) -> list[int]:
    """Recount weighted usage; re-enforce quota when totals or limited/expired drift.

    Returns user ids whose status flipped (e.g. limited→active after superseded
    meters were dropped). Callers should unfreeze remotes for those ids.
    """
    flipped: list[int] = []
    for user in users:
        accounts = list(user.panel_accounts or [])
        before = int(user.used_traffic or 0)
        after = await recount_user_used_traffic(db, user, accounts)
        st = user.status
        # Always re-check when usage moved OR status is stuck limited/expired
        # with leftover quota (users-list recount used to skip enforce → false اتمام حجم).
        if after != before or st in (UserStatus.limited, UserStatus.expired):
            if await enforce_user_quota(db, user):
                flipped.append(int(user.id))
    return flipped


def _as_utc(dt: datetime) -> datetime:
    """Normalize DB datetimes (SQLite often returns naive) to aware UTC."""
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _accounts_need_remote_refresh(accounts: list[PanelAccount], interval: int) -> bool:
    """True if any active account is stale / never synced."""
    if interval <= 0:
        return True
    now = datetime.now(timezone.utc)
    actives = [a for a in accounts if a.status == PanelAccountStatus.active and a.panel]
    if not actives:
        return False
    for a in actives:
        if not a.last_sync_at:
            return True
        age = (now - _as_utc(a.last_sync_at)).total_seconds()
        if age >= interval:
            return True
    return False


def _active_accounts(accounts: list[PanelAccount]) -> list[PanelAccount]:
    return [
        a
        for a in accounts
        if a.status in (PanelAccountStatus.active, PanelAccountStatus.error)
    ]


async def should_push_remotes(
    db: AsyncSession,
    user: User,
    accounts: list[PanelAccount] | None = None,
    *,
    status_changed: bool = False,
    force: bool = False,
    shrink_shared_caps: bool = False,
) -> bool:
    blocked = user.status in (
        UserStatus.limited,
        UserStatus.expired,
        UserStatus.disabled,
    )
    if accounts is None:
        result = await db.execute(
            select(PanelAccount).where(PanelAccount.user_id == user.id)
        )
        accounts = list(result.scalars().all())
    active = _active_accounts(accounts)
    account_coeffs = await account_coefficients_for_user(db, user, accounts)
    lim = int(user.data_limit or 0)
    used = int(user.used_traffic or 0)
    used_ratio = (float(used) / float(lim)) if lim > 0 else 0.0
    # Leftover freeze marks after limited→active / volume top-up → must re-push
    if not blocked:
        from app.services.panel_usage_bulk import QUOTA_FROZEN_MARK

        if any(
            (a.error_message or "") == QUOTA_FROZEN_MARK for a in active
        ):
            return True
    return quota_math.needs_remote_cap_sync(
        status_changed=status_changed,
        blocked=blocked,
        force=force,
        active_panel_count=len(active),
        coefficients=[account_coeffs.get(a.id, 1.0) for a in active],
        shrink_shared_caps=shrink_shared_caps,
        used_ratio=used_ratio,
    )


async def refresh_users_usage_batch(
    db: AsyncSession,
    users: list[User],
    *,
    force: bool = False,
    concurrency: int = 10,
    push_remotes: bool = False,
    quick: bool = False,
    isolated: bool = False,
) -> None:
    """Live-pull usage for many users. Push remotes when shared caps / disable needed.

    quick=True → slightly shorter per-panel timeouts (admin list still
    covers every panel when force=True).
    isolated=True → each user uses its own short-lived session + commit
    (required for concurrent batch — shared AsyncSession drops updates).
    """
    if not users:
        return
    # Concurrent refresh MUST be isolated — AsyncSession is not task-safe.
    if concurrency > 1 and not isolated:
        isolated = True
    sem = asyncio.Semaphore(max(1, concurrency))

    async def _work(session: AsyncSession, u: User) -> None:
        await refresh_usage(session, u, force=force, quick=quick)
        # used_traffic is already Σ(raw × coeff) from refresh_usage
        activated = await activate_on_hold_if_used(session, u)
        changed = bool(activated) or await enforce_user_quota(session, u)
        blocked = u.status in (
            UserStatus.limited,
            UserStatus.expired,
            UserStatus.disabled,
        )
        lim = int(u.data_limit or 0)
        used = int(u.used_traffic or 0)
        near_limit = lim > 0 and used >= int(lim * 0.70)
        # Quick path: still push when quota just flipped OR user is blocked
        # so every panel stays frozen after volume (with coeff) is exhausted.
        # Near-limit also pushes so remotes shrink ceilings before overshoot.
        if quick and not force and not changed and not blocked and not near_limit:
            return
        if (
            quick
            and force
            and not changed
            and not blocked
            and not near_limit
            and not push_remotes
        ):
            # Users-page sync: usage only — skip remote push unless quota flipped.
            return
        result = await session.execute(
            select(PanelAccount).where(PanelAccount.user_id == u.id)
        )
        accounts = list(result.scalars().all())
        multi = len(_active_accounts(accounts)) > 1
        if await should_push_remotes(
            session,
            u,
            accounts,
            status_changed=changed,
            force=bool(push_remotes) or blocked or near_limit,
            shrink_shared_caps=multi,
        ):
            await sync_modify_user(
                session,
                u,
                freeze_fast=blocked,
                skip_nginx_sync=True,
                remote_timeout=8.0 if blocked else 20.0,
            )

    async def _one(u: User) -> None:
        async with sem:
            if not isolated:
                try:
                    await _work(db, u)
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "batch usage refresh failed user=%s: %s",
                        getattr(u, "username", "?"),
                        exc,
                    )
                return

            from app.core.database import AsyncSessionLocal

            uid = int(u.id)
            uname = getattr(u, "username", "?")
            # Two short transactions: (1) pull usage + enforce quota
            # (2) optional remote push. Never hold a write lock across
            # panel HTTP inside sync_modify together with usage scrape.
            try:
                async with _USAGE_SYNC_GATE:
                    used, activated, changed, status_now = (
                        await refresh_usage_pool_safe(
                            uid, force=force, quick=quick
                        )
                    )
                    if used < 0:
                        return
                    blocked = status_now in (
                        UserStatus.limited.value,
                        UserStatus.expired.value,
                        UserStatus.disabled.value,
                        "limited",
                        "expired",
                        "disabled",
                    )
                    # Re-read limit/used briefly for near_limit push decision.
                    lim_f = 0
                    used_f = int(used)
                    async with AsyncSessionLocal() as session:
                        row = (
                            await session.execute(
                                select(User.data_limit, User.used_traffic, User.status)
                                .where(User.id == uid)
                            )
                        ).one_or_none()
                        if row is None:
                            return
                        lim_f = int(row[0] or 0)
                        used_f = int(row[1] or 0)
                        st = row[2]
                        blocked = st in (
                            UserStatus.limited,
                            UserStatus.expired,
                            UserStatus.disabled,
                        )
                    near_limit = lim_f > 0 and used_f >= int(lim_f * 0.80)
                    need_push = True
                    if (
                        quick
                        and not force
                        and not changed
                        and not blocked
                        and not near_limit
                    ):
                        need_push = False
                    if (
                        quick
                        and force
                        and not changed
                        and not blocked
                        and not near_limit
                        and not push_remotes
                    ):
                        need_push = False
                if not need_push:
                    return
                async with AsyncSessionLocal() as session:
                    result = await session.execute(
                        select(User)
                        .where(User.id == uid)
                        .options(
                            selectinload(User.panel_accounts).selectinload(
                                PanelAccount.panel
                            )
                        )
                    )
                    fresh = result.scalar_one_or_none()
                    if fresh is None:
                        return
                    result = await session.execute(
                        select(PanelAccount).where(PanelAccount.user_id == uid)
                    )
                    accounts = list(result.scalars().all())
                    multi = len(_active_accounts(accounts)) > 1
                    blocked = fresh.status in (
                        UserStatus.limited,
                        UserStatus.expired,
                        UserStatus.disabled,
                    )
                    lim2 = int(fresh.data_limit or 0)
                    used2 = int(fresh.used_traffic or 0)
                    near2 = lim2 > 0 and used2 >= int(lim2 * 0.80)
                    if await should_push_remotes(
                        session,
                        fresh,
                        accounts,
                        status_changed=changed,
                        force=bool(push_remotes) or blocked or near2,
                        shrink_shared_caps=multi,
                    ):
                        await sync_modify_user(
                            session,
                            fresh,
                            freeze_fast=blocked,
                            skip_nginx_sync=True,
                            remote_timeout=8.0 if blocked else 20.0,
                        )
                    await session.commit()
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "batch usage refresh failed user=%s: %s", uname, exc
                )

    await asyncio.gather(*[_one(u) for u in users])


async def refresh_usage(
    db: AsyncSession,
    user: User,
    *,
    force: bool = False,
    min_interval: int | None = None,
    quick: bool = False,
) -> int:
    """Pull live usage from remote panels and apply Astra coefficients.

    PanelAccount.used_traffic = raw bytes from panel.
    User.used_traffic = Σ (weighted_i) across ALL panels for this user.
    """
    settings = get_settings()
    interval = settings.USAGE_REFRESH_SECONDS if min_interval is None else min_interval

    result = await db.execute(
        select(PanelAccount)
        .where(PanelAccount.user_id == user.id)
        .options(selectinload(PanelAccount.panel))
    )
    accounts = list(result.scalars().all())

    # Split legacy merged panel accounts into per-group remotes when needed
    # so coefficients stay exact on shared panels.
    # NEVER on quick/sub path — provision of 20+ panels blocks the event loop
    # and causes nginx 502 on subscription feeds.
    if not quick:
        try:
            ug = await db.execute(
                select(UserGroup.group_id).where(UserGroup.user_id == user.id)
            )
            gids = [row[0] for row in ug.all()]
            targets = await resolve_panels_for_groups(db, gids) if gids else []
            have = {
                (int(a.panel_id), int(a.group_id))
                for a in accounts
                if getattr(a, "group_id", None) is not None
            }
            legacy_panels = {
                int(a.panel_id)
                for a in accounts
                if getattr(a, "group_id", None) is None
                and a.status
                in (
                    PanelAccountStatus.active,
                    PanelAccountStatus.error,
                    PanelAccountStatus.pending,
                )
            }
            missing = False
            for panel, _cfg, gid in targets:
                key = (int(panel.id), int(gid))
                if key in have:
                    continue
                # Legacy row can cover one group on first provision; still need split
                # when this panel has 2+ group targets.
                n_on_panel = sum(1 for p, _, _g in targets if p.id == panel.id)
                if n_on_panel > 1 or int(panel.id) not in legacy_panels:
                    missing = True
                    break
            if missing and targets:
                await provision_user_on_panels(db, user, targets)
                result = await db.execute(
                    select(PanelAccount)
                    .where(PanelAccount.user_id == user.id)
                    .options(selectinload(PanelAccount.panel))
                )
                accounts = list(result.scalars().all())
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "per-group split user=%s: %s",
                getattr(user, "username", "?"),
                _exc_msg(exc),
            )
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
            # Reload accounts after rollback so the rest of refresh can continue
            try:
                result = await db.execute(
                    select(PanelAccount)
                    .where(PanelAccount.user_id == user.id)
                    .options(selectinload(PanelAccount.panel))
                )
                accounts = list(result.scalars().all())
            except Exception:  # noqa: BLE001
                pass

    account_coeffs = await account_coefficients_for_user(db, user, accounts)

    # Same-session Astra traffic sync — avoids nested SQLite sessions in the
    # Astra adapter that used to stall / miss usage until the admin UI opened.
    astra_synced: set[int] = set()
    try:
        from app.services import astra_node as astra_node_svc

        for account in accounts:
            panel = account.panel
            if (
                not panel
                or panel.type != PanelType.astra
                or not _panel_is_active(panel)
            ):
                continue
            pid = int(panel.id)
            if pid in astra_synced:
                continue
            try:
                await astra_node_svc.sync_traffic_from_xray(db, panel)
                astra_synced.add(pid)
            except Exception:  # noqa: BLE001
                logger.debug(
                    "inline astra sync failed panel=%s", pid, exc_info=True
                )
        # Mirror Astra client cumulatives onto this user's accounts
        for account in accounts:
            panel = account.panel
            if not panel or panel.type != PanelType.astra:
                continue
            if account.status not in (
                PanelAccountStatus.active,
                PanelAccountStatus.error,
            ):
                continue
            email = (account.remote_username or user.username or "").strip()
            if not email:
                continue
            client = await astra_node_svc.get_client(db, panel.id, email)
            if not client:
                continue
            got = int(client.used_up or 0) + int(client.used_down or 0)
            account.used_traffic = max(int(account.used_traffic or 0), got)
            account.last_sync_at = datetime.now(timezone.utc)
            if user.status == UserStatus.on_hold and got > 0:
                setattr(user, "_hold_remote_activated", True)
    except Exception:  # noqa: BLE001
        logger.debug("astra inline usage apply failed", exc_info=True)

    waiting_hold = (
        user.status == UserStatus.on_hold and _on_hold_duration_seconds(user) > 0
    )
    need_remote = (
        force
        or waiting_hold
        or _accounts_need_remote_refresh(accounts, interval)
    )
    if need_remote:
        # End the implicit read transaction BEFORE remote HTTP so the pool
        # connection is returned (idle-in-transaction was starving /sub).
        # expire_on_commit=False keeps account/panel instances usable in memory.
        try:
            await db.commit()
        except Exception:  # noqa: BLE001
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
        # force (admin users page / detail): pull EVERY active|error remote.
        # quick alone (sub bg): fail-faster, but still cover all panels in waves —
        # never cancel half the configs because of a tiny flat timeout.
        pullable = [
            a
            for a in accounts
            if a.panel
            and _panel_is_active(a.panel)
            and a.panel.type != PanelType.astra
            and a.status
            in (
                PanelAccountStatus.active,
                PanelAccountStatus.error,
            )
            and (a.remote_username or a.remote_id or user.username)
        ]
        n_pull = len(pullable)
        # quick MUST win over force for budgets — otherwise bg/quota
        # force+quick still burned 56s+ and starved the DB pool (pulled=0).
        if quick:
            # Small waves — keep event loop free for /health + API under sub stampede.
            # Misses keep previous meters; hot/fleet/sub later fills gaps.
            per_try = 4.5
            tries = 1
            panel_conc = 3
            waves = max(1, (n_pull + panel_conc - 1) // panel_conc) if n_pull else 1
            overall_budget = min(28.0, max(10.0, waves * (per_try + 0.4) + 2.0))
            do_miss_retry = False
        elif force:
            # Admin list: still cover all panels, but calm concurrency.
            per_try = 8.0
            tries = 1
            panel_conc = 4
            waves = max(1, (n_pull + panel_conc - 1) // panel_conc) if n_pull else 1
            wave_budget = per_try * tries + 1.5
            overall_budget = min(60.0, max(16.0, waves * wave_budget + 4.0))
            do_miss_retry = True
        else:
            per_try = 5.0
            tries = 1
            panel_conc = 4
            waves = max(1, (n_pull + panel_conc - 1) // panel_conc) if n_pull else 1
            overall_budget = min(32.0, max(10.0, waves * (per_try + 0.8) + 3.0))
            do_miss_retry = False

        panel_sem = asyncio.Semaphore(max(1, panel_conc))

        async def _remote(
            account: PanelAccount,
        ) -> tuple[PanelAccount, AdapterResult | None]:
            async with panel_sem:
                names = remote_lookup_username_fallbacks(
                    user.username, account.remote_username
                )
                rid = (
                    account.remote_id
                    or account.remote_username
                    or (names[0] if names else None)
                )
                last: AdapterResult | None = None
                for attempt in range(tries):
                    for uname in names:
                        adapter = get_adapter(account.panel)
                        try:
                            try:
                                coro = adapter.get_usage(
                                    uname, rid, expand_links=False
                                )  # type: ignore[call-arg]
                            except TypeError:
                                coro = adapter.get_usage(uname, rid)
                            res = await asyncio.wait_for(coro, timeout=per_try)
                            last = res
                            if res and res.success:
                                # Stick to the casing that actually exists on panel.
                                if (account.remote_username or "") != uname:
                                    account.remote_username = uname
                                return account, res
                            if res and not _is_not_found_err(res.error):
                                break  # non-404 — don't case-fallback
                        except Exception as exc:  # noqa: BLE001
                            # Debug only — WARNING×panels×users flooded journald/CPU.
                            logger.debug(
                                "get_usage exception user=%s panel=%s try=%s: %s",
                                user.username,
                                account.panel_id,
                                attempt + 1,
                                _exc_msg(exc),
                            )
                        finally:
                            close = getattr(adapter, "close", None)
                            if callable(close):
                                try:
                                    await close()
                                except Exception:  # noqa: BLE001
                                    pass
                    if attempt + 1 < tries:
                        await asyncio.sleep(0.12)
                return account, last

        async def _run_wave(
            subset: list[PanelAccount], *, budget: float
        ) -> list[tuple[PanelAccount, AdapterResult | None]]:
            if not subset:
                return []
            tasks = [asyncio.create_task(_remote(a)) for a in subset]
            # force: wait for the full wave (each call already has per_try).
            # Soft budget is a safety net only — unfinished go to retry wave.
            done, pending = await asyncio.wait(tasks, timeout=max(1.0, budget))
            cancelled = 0
            for t in pending:
                t.cancel()
                cancelled += 1
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            out: list[tuple[PanelAccount, AdapterResult | None]] = []
            for t in done:
                try:
                    out.append(t.result())
                except Exception:  # noqa: BLE001
                    pass
            if cancelled:
                logger.warning(
                    "refresh_usage wave timeout user=%s asked=%s got=%s cancelled=%s "
                    "budget=%.1f force=%s",
                    user.username,
                    len(subset),
                    len(out),
                    cancelled,
                    budget,
                    force,
                )
            return out

        outcomes: list[tuple[PanelAccount, AdapterResult | None]] = []
        if pullable:
            outcomes = await _run_wave(pullable, budget=overall_budget)
            if do_miss_retry:
                ok_ids = {
                    int(a.id)
                    for a, res in outcomes
                    if res is not None and res.success and a.id is not None
                }
                missed = [a for a in pullable if int(a.id) not in ok_ids]
                if missed:
                    # Second chance for panels that timed out or failed.
                    if quick:
                        retry_budget = min(
                            8.0,
                            max(3.0, ((len(missed) + panel_conc - 1) // panel_conc)
                            * (per_try + 0.5)),
                        )
                    else:
                        retry_budget = min(
                            45.0,
                            max(10.0, ((len(missed) + panel_conc - 1) // panel_conc)
                            * (per_try * tries + 2.0)),
                        )
                    outcomes.extend(await _run_wave(missed, budget=retry_budget))

        now = datetime.now(timezone.utc)
        from app.adapters.http_utils import is_share_link

        ok_n = 0
        seen_ok: set[int] = set()
        for account, res in outcomes:
            if res is None:
                continue
            if res.success:
                aid = int(account.id)
                if aid in seen_ok:
                    continue
                seen_ok.add(aid)
                ok_n += 1
                _note_hold_signal(user, res)
                got = int(res.used_traffic or 0)
                # Live panel counter is absolute. Do not keep max(stored, got):
                # that froze fake tens of GB after the real panel had reset
                # or never held that much. Sibling rows of the same remote
                # must follow the same counter or the max() total keeps the lie.
                rem_key = (account.remote_username or "").strip().lower()
                group = [account]
                if rem_key:
                    group = [
                        row
                        for row in (user.panel_accounts or [])
                        if int(row.panel_id) == int(account.panel_id)
                        and (row.remote_username or "").strip().lower() == rem_key
                    ] or [account]
                for tgt in group:
                    if got < int(tgt.used_traffic or 0):
                        continue
                    tgt.used_traffic = max(int(tgt.used_traffic or 0), got)
                    tgt.last_remote_raw = got
                panel = account.panel
                # Never replace real share links with raw /sub refs from usage pulls.
                # Replace when live identity (UUID) changed — stale UUID = dead ping.
                from app.adapters.http_utils import should_replace_share_links

                new_shares = [
                    str(x) for x in (res.links or []) if x and is_share_link(str(x))
                ]
                if new_shares:
                    old_shares = [
                        str(x)
                        for x in (account.links or [])
                        if x and is_share_link(str(x))
                    ]
                    if should_replace_share_links(old_shares, new_shares):
                        account.links = new_shares
                        account.links_by_group = None
                    else:
                        logger.info(
                            "refresh_usage keep links user=%s panel=%s old=%s new=%s",
                            user.username,
                            account.panel_id,
                            len(old_shares),
                            len(new_shares),
                        )
                account.last_sync_at = now
                # Do NOT touch panel.last_ok_at here — concurrent usage pulls
                # updating the same Panel row caused Postgres deadlocks and
                # aborted the weighted used_traffic commit.
                if account.status == PanelAccountStatus.error:
                    account.status = PanelAccountStatus.active
                    account.error_message = None
            else:
                logger.warning(
                    "get_usage failed user=%s panel=%s: %s",
                    user.username,
                    account.panel_id,
                    res.error,
                )

        miss_n = max(0, n_pull - ok_n)
        logger.info(
            "refresh_usage user=%s panels=%s pullable=%s ok=%s miss=%s "
            "force=%s quick=%s budget=%s",
            user.username,
            len(accounts),
            n_pull,
            ok_n,
            miss_n,
            force,
            quick,
            overall_budget,
        )

    # Refresh coeffs in case new accounts appeared (should not, but cheap)
    account_coeffs = await account_coefficients_for_user(db, user, accounts)
    total = await _weighted_total(accounts, account_coeffs)
    total = _assign_usage_after_meter_update(user, total, live_pull=True)
    await db.flush()
    return total


async def refresh_usage_pool_safe(
    user_id: int,
    *,
    force: bool = False,
    quick: bool = True,
    sub_live: bool = False,
    admin_check: bool = False,
) -> tuple[int, bool, bool, str]:
    """Like refresh_usage but never holds a pool connection during remote HTTP.

    Opens a short session to load + touch panel attrs, closes it (returns the
    connection), runs get_usage, then opens a new session to apply meters and
    recount. Returns ``(used, activated, quota_changed, status)``; used=-1 if
    the user is missing / not pullable.

    Concurrent calls for the same ``user_id`` within 5s share one in-flight
    Future (single-flight) so /sub Update bursts never stampede the same panels.

    ``admin_check=True`` (چک مصرف دقیق): bypasses the global pull gate, includes
    pending remotes with a username, and uses a short high-concurrency worker
    fan-out so the users-page button returns in seconds.
    """
    from app.core.database import pool_pressure_blocks_background

    uid = int(user_id)
    # Under pool pressure: recount from local meters only — never stampede remotes
    # (that froze /api/users for 10s+ and returned 500s).
    # Admin check still tries a brief remote pull — operator explicitly asked.
    if pool_pressure_blocks_background() and not admin_check:
        try:
            total = await recount_user_usage_pool_safe(uid)
            return (int(total), False, False, "pool_busy")
        except Exception:  # noqa: BLE001
            return (-1, False, False, "pool_busy")

    now = time.monotonic()
    if not force and not admin_check:
        existing = _USAGE_FLIGHT.get(uid)
        if existing is not None and not existing.done():
            try:
                return await asyncio.shield(existing)
            except Exception:  # noqa: BLE001
                pass
        last_ts = float(_USAGE_FLIGHT_TS.get(uid, 0.0) or 0.0)
        if now - last_ts < _USAGE_FLIGHT_TTL and existing is not None and existing.done():
            try:
                return existing.result()
            except Exception:  # noqa: BLE001
                pass

    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()
    _USAGE_FLIGHT[uid] = fut
    _USAGE_FLIGHT_TS[uid] = now
    try:
        if admin_check:
            # Don't wait behind background /sub pulls — operator is watching.
            result = await _refresh_usage_pool_safe_inner(
                uid, force=True, quick=False, admin_check=True
            )
        else:
            async with _USAGE_PULL_GATE:
                result = await _refresh_usage_pool_safe_inner(
                    uid, force=force, quick=quick, admin_check=False, sub_live=sub_live
                )
        if not fut.done():
            fut.set_result(result)
        return result
    except asyncio.CancelledError:
        # A timed-out owner must release any callers sharing this pull.
        if not fut.done():
            fut.set_result((-1, False, False, "cancelled"))
        if _USAGE_FLIGHT.get(uid) is fut:
            _USAGE_FLIGHT.pop(uid, None)
        raise
    except Exception as exc:  # noqa: BLE001
        if not fut.done():
            fut.set_exception(exc)
        raise
    finally:
        # Keep completed future briefly for coalescing late joiners.
        async def _clear(u: int = uid, f: asyncio.Future = fut) -> None:
            await asyncio.sleep(_USAGE_FLIGHT_TTL)
            if _USAGE_FLIGHT.get(u) is f:
                _USAGE_FLIGHT.pop(u, None)

        try:
            asyncio.create_task(_clear(), name=f"usage-flight-clear-{uid}")
        except Exception:  # noqa: BLE001
            _USAGE_FLIGHT.pop(uid, None)


async def _refresh_usage_pool_safe_inner(
    user_id: int,
    *,
    force: bool = False,
    quick: bool = True,
    sub_live: bool = False,
    admin_check: bool = False,
) -> tuple[int, bool, bool, str]:
    from app.core.database import AsyncSessionLocal

    pullable: list[tuple[int, Panel, str, str | None, int]] = []
    username = ""
    astra_panel_ids: list[int] = []
    async with AsyncSessionLocal() as db:
        # Sequential loads only — sibling selectinloads trip asyncpg
        # "another operation is in progress" on a single AsyncSession.
        from sqlalchemy.orm.attributes import set_committed_value

        user = (
            await db.execute(select(User).where(User.id == int(user_id)))
        ).scalar_one_or_none()
        if user is None:
            return (-1, False, False, "")
        if user.status not in (
            UserStatus.active,
            UserStatus.on_hold,
            UserStatus.limited,
        ):
            return (-1, False, False, str(getattr(user.status, "value", user.status)))
        username = str(user.username or "")
        accounts = list(
            (
                await db.execute(
                    select(PanelAccount).where(
                        PanelAccount.user_id == int(user_id)
                    )
                )
            )
            .scalars()
            .all()
        )
        panel_ids = list({int(a.panel_id) for a in accounts if a.panel_id})
        panels_by_id: dict[int, Panel] = {}
        if panel_ids:
            for p in (
                await db.execute(select(Panel).where(Panel.id.in_(panel_ids)))
            ).scalars().all():
                panels_by_id[int(p.id)] = p
        # Only panels where this user actually has a panel_accounts row.
        # Dedupe by (panel_id, remote_username) so one hydrate never hits the
        # same remote twice (was flooding Worker with duplicate get_usage).
        seen_remote: set[tuple[int, str]] = set()
        for account in accounts:
            panel = panels_by_id.get(int(account.panel_id))
            if panel is not None:
                set_committed_value(account, "panel", panel)
            if not panel or not _panel_is_active(panel):
                continue
            if panel.type == PanelType.astra:
                pid = int(panel.id)
                if pid not in astra_panel_ids:
                    astra_panel_ids.append(pid)
                continue
            if account.status not in (
                PanelAccountStatus.active,
                PanelAccountStatus.error,
                PanelAccountStatus.pending,
            ):
                continue
            # Pending without a meter is still provisioning — skip live pull
            # unless this is an explicit admin check (operator wants truth now).
            if (
                not admin_check
                and account.status == PanelAccountStatus.pending
                and int(account.used_traffic or 0) <= 0
            ):
                continue
            uname = (account.remote_username or "").strip()
            if not uname:
                uname = (account.remote_id or user.username or "").strip()
            if not uname:
                continue
            dedupe_key = (int(panel.id), uname.lower())
            if dedupe_key in seen_remote:
                continue
            seen_remote.add(dedupe_key)
            # Expunge after load — rollback would expire password/url and break
            # get_adapter (usage stuck at 0 while remote already has traffic).
            panel = _touch_panel_for_detach(panel, db)
            rid = account.remote_id or account.remote_username or uname or None
            pullable.append(
                (
                    int(account.id),
                    panel,
                    uname,
                    str(rid) if rid else None,
                    int(account.used_traffic or 0),
                )
            )
        # End read txn before any xray/OS/remote await (idle-in-transaction fix).
        # Panels already expunged above — rollback will not strip their attrs.
        await db.rollback()
    # Session closed → pool connection returned.

    # Push exact remotes into Worker priority-probe so meters land in ~3s.
    try:
        from app.services import usage_priority as uprio

        await uprio.enqueue_user_remotes(
            int(user_id), ttl=600.0 if admin_check else 900.0
        )
    except Exception:  # noqa: BLE001
        pass
    if admin_check:
        try:
            from app.services import usage_tiers as utiers

            utiers.mark_create_touch(int(user_id))
        except Exception:  # noqa: BLE001
            pass

    # Astra local sync in its own short sessions (no hold across awaits).
    if astra_panel_ids:
        try:
            from app.services import astra_node as astra_node_svc

            for pid in astra_panel_ids:
                try:
                    async with AsyncSessionLocal() as sdb:
                        panel = await sdb.get(Panel, int(pid))
                        if (
                            panel is None
                            or panel.type != PanelType.astra
                            or not _panel_is_active(panel)
                        ):
                            continue
                        await astra_node_svc.sync_traffic_from_xray(sdb, panel)
                        email = (username or "").strip()
                        if email:
                            # Mirror this user's Astra meters onto accounts.
                            result = await sdb.execute(
                                select(PanelAccount)
                                .where(
                                    PanelAccount.user_id == int(user_id),
                                    PanelAccount.panel_id == int(pid),
                                    PanelAccount.status.in_(
                                        (
                                            PanelAccountStatus.active,
                                            PanelAccountStatus.error,
                                        )
                                    ),
                                )
                            )
                            now = datetime.now(timezone.utc)
                            for account in result.scalars().all():
                                em = (
                                    account.remote_username or username or ""
                                ).strip() or email
                                client = await astra_node_svc.get_client(
                                    sdb, int(pid), em
                                )
                                if not client:
                                    continue
                                got = int(client.used_up or 0) + int(
                                    client.used_down or 0
                                )
                                account.used_traffic = max(int(account.used_traffic or 0), got)
                                account.last_sync_at = now
                        await sdb.commit()
                except Exception:  # noqa: BLE001
                    logger.debug(
                        "pool-safe astra sync failed user=%s panel=%s",
                        username,
                        pid,
                        exc_info=True,
                    )
        except Exception:  # noqa: BLE001
            pass

    # Cover every live remote in small waves — never stampede 15+ panels at once
    # (that pegged the single uvicorn loop + flooded journald with timeouts).
    # Accuracy: still visit all pullable; slow panels keep previous meters.
    # admin_check: workers already hold meter_cache — fan out fast & wide.
    if admin_check:
        # Live GET /api/user, not a 3s give-up. A short miss kept the old
        # high-water meter and «چک مصرف» reprinted it as if it were confirmed.
        per_try = 12.0
        panel_conc = 12
    elif quick:
        per_try = 4.5
        panel_conc = 3
    else:
        per_try = 10.0
        panel_conc = 5
    results: dict[int, AdapterResult] = {}
    # Prioritize the busiest two PasarGuard meters on an interactive refresh.
    # Other meters still run through the normal bounded worker path.
    direct_ids = set()
    if sub_live:
        pullable.sort(key=lambda item: item[4], reverse=True)
        candidates = [
            aid for aid, panel, _, _, _ in pullable
            if panel.type == PanelType.pasarguard
            and time.monotonic() >= _SUB_DIRECT_BACKOFF.get(int(panel.id), 0)
        ]
        direct_ids = set(candidates[:2])
    # Rate-limit timeout spam (one line per panel per 60s).
    _usage_warn_ts: dict[int, float] = getattr(
        refresh_usage_pool_safe, "_warn_ts", {}
    )
    setattr(refresh_usage_pool_safe, "_warn_ts", _usage_warn_ts)

    async def _one(
        aid: int,
        panel: Panel,
        uname: str,
        rid: str | None,
        group_id: int | None,
    ) -> None:
        from app.core.panel_circuit import (
            note_panel_ok,
            note_panel_timeout,
            panel_circuit_open,
        )

        pid = int(panel.id)
        circuit_open = panel_circuit_open(pid)
        if circuit_open and not admin_check and aid not in direct_ids:
            return
        # Exact stored remote only — never spray _g/_p aliases (404 storms).
        name = (uname or "").strip()
        if not name:
            return
        adapter = get_adapter(panel)
        try:
            if aid in direct_ids and not getattr(adapter, "require_worker", False):
                local = getattr(adapter, "_local", adapter)
                try:
                    direct = await asyncio.wait_for(
                        local.get_usage(name, rid, expand_links=False), timeout=2.5
                    )
                    if direct.success and direct.remote_username == name:
                        results[aid] = direct
                        return
                except Exception:
                    logger.debug("subscription direct probe failed panel=%s", pid)
                _SUB_DIRECT_BACKOFF[pid] = time.monotonic() + 30
                if circuit_open or local is adapter:
                    return
            try:
                try:
                    coro = adapter.get_usage(  # type: ignore[call-arg]
                        name,
                        rid or name,
                        expand_links=False,
                        bypass_cache=bool(force),
                    )
                except TypeError:
                    try:
                        coro = adapter.get_usage(  # type: ignore[call-arg]
                            name, rid or name, expand_links=False
                        )
                    except TypeError:
                        coro = adapter.get_usage(name, rid or name)
                res = await asyncio.wait_for(coro, timeout=per_try)
                if res is not None and res.success:
                    note_panel_ok(pid)
                    results[aid] = res
                    return
                if admin_check:
                    local = getattr(adapter, "_local", None)
                    if local is not None and local is not adapter:
                        try:
                            try:
                                local_coro = local.get_usage(  # type: ignore[call-arg]
                                    name, rid or name, expand_links=False
                                )
                            except TypeError:
                                local_coro = local.get_usage(name, rid or name)
                            local_res = await asyncio.wait_for(local_coro, timeout=12.0)
                            if local_res is not None and local_res.success:
                                note_panel_ok(pid)
                                results[aid] = local_res
                                return
                        except Exception:  # noqa: BLE001
                            pass
                err = (getattr(res, "error", None) or "") if res else ""
                # Terminal miss — do not retry aliases.
                if "404" in err or "not found" in err.lower():
                    return
            except Exception as exc:  # noqa: BLE001
                msg = _exc_msg(exc)
                if "Timeout" in msg or isinstance(exc, asyncio.TimeoutError):
                    note_panel_timeout(pid, reason=msg)
                    return
                now_m = time.monotonic()
                last = float(_usage_warn_ts.get(pid) or 0.0)
                if now_m - last >= 60.0:
                    _usage_warn_ts[pid] = now_m
                    logger.info(
                        "pool-safe get_usage soft-fail user=%s panel=%s name=%s: %s",
                        username,
                        pid,
                        name,
                        msg,
                    )
            _ = group_id  # retained for call-site compat
        finally:
            close = getattr(adapter, "close", None)
            if callable(close):
                try:
                    await close()
                except Exception:  # noqa: BLE001
                    pass

    # Reload group_id for candidates (stored in pullable as prev used only).
    aid_gid: dict[int, int | None] = {}
    try:
        async with AsyncSessionLocal() as sdb:
            rows = (
                await sdb.execute(
                    select(PanelAccount.id, PanelAccount.group_id).where(
                        PanelAccount.id.in_([p[0] for p in pullable] or [-1])
                    )
                )
            ).all()
            for aid, gid in rows:
                aid_gid[int(aid)] = int(gid) if gid is not None else None
            await sdb.rollback()
    except Exception:  # noqa: BLE001
        pass

    if pullable:
        # Hard wall so one sub refresh cannot own the event loop for a minute.
        if admin_check:
            wall = 28.0
        elif quick:
            wall = 28.0
        else:
            wall = 55.0
        t_deadline = time.monotonic() + wall
        sem = asyncio.Semaphore(max(1, panel_conc))

        async def _gated(item: tuple) -> None:
            aid, panel, uname, rid, _prev = item
            if time.monotonic() >= t_deadline:
                return
            async with sem:
                if time.monotonic() >= t_deadline:
                    return
                await _one(aid, panel, uname, rid, aid_gid.get(int(aid)))

        expected = {aid: (int(panel.id), name, rid, raw)
                    for aid, panel, name, rid, raw in pullable}
        pending = {asyncio.create_task(_gated(item)) for item in pullable}
        published = set()
        latest = None
        activated = changed = False
        try:
            while pending:
                left = t_deadline - time.monotonic()
                if left <= 0:
                    break
                done, pending = await asyncio.wait(
                    pending, timeout=min(left, 1.5 if published else 0.5)
                )
                for task in done:
                    if not task.cancelled() and task.exception():
                        logger.debug("usage probe failed uid=%s", user_id)
                fresh = results.keys() - published
                if fresh:
                    batch = {aid: results[aid] for aid in sorted(fresh)}
                    latest = await _publish_usage_batch(user_id, username, batch, expected)
                    activated |= latest[1]
                    changed |= latest[2]
                    published.update(fresh)
        finally:
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        if latest is not None:
            return latest[0], activated, changed, latest[3]
    return await _publish_usage_batch(user_id, username, {}, {})


async def _publish_usage_batch(user_id, username, results, expected):
    """Merge completed reads with the last known meters of unavailable panels."""
    from app.core.database import AsyncSessionLocal

    for attempt in range(2):
        try:
            async with AsyncSessionLocal() as db:
                # Lock accounts before reading the total. No network I/O during merge.
                await db.execute(
                    select(PanelAccount.id).where(PanelAccount.user_id == user_id)
                    .order_by(PanelAccount.id).with_for_update()
                )
                result = await db.execute(
                    select(User)
                    .where(User.id == int(user_id))
                    .options(
                        selectinload(User.panel_accounts).selectinload(
                            PanelAccount.panel
                        ),
                        selectinload(User.groups),
                    )
                )
                user = result.scalar_one_or_none()
                if user is None:
                    return (-1, False, False, "")
                now = datetime.now(timezone.utc)
                from app.adapters.http_utils import is_share_link

                by_id = {int(a.id): a for a in (user.panel_accounts or [])}
                siblings: dict[tuple[int, str], list] = {}
                for row in user.panel_accounts or []:
                    rem_key = (row.remote_username or "").strip().lower()
                    if rem_key:
                        siblings.setdefault((int(row.panel_id), rem_key), []).append(row)
                snapped: set[int] = set()
                for aid, res in results.items():
                    account = by_id.get(int(aid))
                    if account is None or int(account.id) in snapped:
                        continue
                    pid, name, rid, previous = expected[aid]
                    current_name = (account.remote_username or account.remote_id or user.username).strip()
                    current_id = account.remote_id or current_name
                    if (account.status == PanelAccountStatus.deleted
                            or int(account.panel_id) != pid or current_name != name
                            or str(current_id) != rid or int(account.used_traffic or 0) < previous):
                        continue
                    got = int(res.used_traffic or 0)
                    rem_key = (account.remote_username or "").strip().lower()
                    group = (
                        siblings.get((int(account.panel_id), rem_key), [account])
                        if rem_key
                        else [account]
                    )
                    for tgt in group:
                        if tgt.status == PanelAccountStatus.deleted or int(tgt.id) in snapped:
                            continue
                        snapped.add(int(tgt.id))
                        if got < int(tgt.used_traffic or 0):
                            continue
                        tgt.used_traffic = max(int(tgt.used_traffic or 0), got)
                        tgt.last_remote_raw = got
                        tgt.last_sync_at = now
                    panel = account.panel
                    from app.adapters.http_utils import should_replace_share_links

                    new_shares = [
                        str(x)
                        for x in (res.links or [])
                        if x and is_share_link(str(x))
                    ]
                    if new_shares:
                        old_shares = [
                            str(x)
                            for x in (account.links or [])
                            if x and is_share_link(str(x))
                        ]
                        if should_replace_share_links(old_shares, new_shares):
                            account.links = new_shares
                            account.links_by_group = None
                    if account.status == PanelAccountStatus.error:
                        account.status = PanelAccountStatus.active
                        account.error_message = None
                accounts = list(user.panel_accounts or [])
                account_coeffs = await account_coefficients_for_user(
                    db, user, accounts
                )
                total = await _weighted_total(accounts, account_coeffs)
                total = _assign_usage_after_meter_update(
                    user, total, live_pull=True
                )
                activated = await activate_on_hold_if_used(db, user)
                changed = bool(activated) or await enforce_user_quota(db, user)
                if user.status == UserStatus.active:
                    from app.services.panel_usage_bulk import QUOTA_FROZEN_MARK

                    for acc in accounts:
                        if (acc.error_message or "") == QUOTA_FROZEN_MARK:
                            acc.error_message = None
                await db.commit()
                try:
                    mark_live_usage_priority(int(user_id))
                except Exception:  # noqa: BLE001
                    pass
                try:
                    from app.api.subscription import invalidate_user_feed_cache

                    invalidate_user_feed_cache(int(user_id))
                except Exception:  # noqa: BLE001
                    pass
                st = getattr(user.status, "value", user.status)
                blocked_now = user.status in (
                    UserStatus.limited,
                    UserStatus.expired,
                    UserStatus.disabled,
                )
                # Flip to limited/expired must cut remotes here — callers often
                # time out before sync_modify finishes all panels.
                if changed and blocked_now:
                    try:
                        asyncio.create_task(
                            _freeze_quota_users(
                                [int(user_id)],
                                remote_timeout=12.0,
                                concurrency=14,
                                wall=90.0,
                            )
                        )
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "schedule freeze after quota flip failed user=%s",
                            username,
                            exc_info=True,
                        )
                elif changed and user.status == UserStatus.active:
                    # Auto-shrink may flip limited→active — remount remotes.
                    try:
                        uid_i = int(user_id)

                        async def _unfreeze_after_shrink() -> None:
                            from app.core.database import AsyncSessionLocal as _SL

                            try:
                                async with _SL() as sdb:
                                    u2 = (
                                        await sdb.execute(
                                            select(User)
                                            .where(User.id == uid_i)
                                            .options(
                                                selectinload(
                                                    User.panel_accounts
                                                ).selectinload(PanelAccount.panel),
                                                selectinload(User.groups),
                                            )
                                        )
                                    ).scalar_one_or_none()
                                    if u2 is None or u2.status != UserStatus.active:
                                        return
                                    await sync_modify_user(
                                        sdb,
                                        u2,
                                        skip_nginx_sync=True,
                                        freeze_fast=False,
                                        remote_timeout=14,
                                    )
                                    await sdb.commit()
                            except Exception:  # noqa: BLE001
                                logger.warning(
                                    "unfreeze after shrink failed user_id=%s",
                                    uid_i,
                                    exc_info=True,
                                )

                        asyncio.create_task(_unfreeze_after_shrink())
                    except Exception:  # noqa: BLE001
                        logger.debug(
                            "schedule unfreeze after shrink failed user=%s",
                            username,
                            exc_info=True,
                        )
                return (
                    int(user.used_traffic or total or 0),
                    bool(activated),
                    bool(changed),
                    str(st),
                )
        except Exception:  # noqa: BLE001
            logger.warning(
                "pool-safe apply/recount user=%s attempt=%s",
                username,
                attempt,
                exc_info=True,
            )
            if attempt >= 1:
                # Last resort: DB recount from whatever meters already stored
                total = await recount_user_usage_pool_safe(int(user_id))
                return (int(total), False, False, "")
            await asyncio.sleep(0.2)
    return (-1, False, False, "")


async def enforce_user_quota(db: AsyncSession, user: User, *, schedule_kill: bool = True) -> bool:
    """Apply expire / data-limit status. Returns True if status changed.

    When used_astra (sum of all panels × coeffs) hits data_limit → limited.
    Remotes are disabled via sync_modify even if the upstream panel still
    shows leftover traffic. On flip to limited/expired, schedules immediate
    multi-panel KILL_USER after the current transaction commits.
    """
    if user.status in (UserStatus.disabled, UserStatus.on_hold):
        return False

    now = int(time.time())
    old = user.status
    new = old

    expired = bool(user.expire and int(user.expire) > 0 and now >= int(user.expire))
    limited = quota_math.is_quota_exhausted(
        int(user.used_traffic or 0), int(user.data_limit or 0)
    )

    if expired:
        new = UserStatus.expired
    elif limited:
        new = UserStatus.limited
    elif old in (UserStatus.limited, UserStatus.expired):
        new = UserStatus.active

    if new == old:
        return False

    user.status = new
    await db.flush()
    logger.info(
        "quota status user=%s %s → %s used=%s limit=%s",
        user.username,
        old.value if hasattr(old, "value") else old,
        new.value if hasattr(new, "value") else new,
        int(user.used_traffic or 0),
        int(user.data_limit or 0),
    )
    if new == UserStatus.active and old in (
        UserStatus.limited,
        UserStatus.expired,
    ):
        try:
            from app.services.worker_commands import clear_kill_cooldown

            clear_kill_cooldown(int(user.id))
        except Exception:  # noqa: BLE001
            pass
    if new in (UserStatus.limited, UserStatus.expired, UserStatus.disabled):
        # Instantly drop share links so /sub cannot keep serving configs
        # while remote disables are still in flight.
        try:
            for acc in list(getattr(user, "panel_accounts", None) or []):
                if getattr(acc, "status", None) == PanelAccountStatus.deleted:
                    continue
                try:
                    acc.links = []
                except Exception:  # noqa: BLE001
                    pass
                if hasattr(acc, "links_by_group"):
                    try:
                        acc.links_by_group = None
                    except Exception:  # noqa: BLE001
                        pass
            # Also clear via SQL for accounts not loaded on the relationship.
            await db.execute(
                PanelAccount.__table__.update()
                .where(
                    PanelAccount.user_id == int(user.id),
                    PanelAccount.status != PanelAccountStatus.deleted,
                )
                .values(links=[], links_by_group=None)
            )
        except Exception:  # noqa: BLE001
            logger.debug(
                "quota flip link-strip failed user=%s",
                getattr(user, "username", None),
                exc_info=True,
            )
    if schedule_kill and new in (UserStatus.limited, UserStatus.expired, UserStatus.disabled):
        try:
            uid = int(user.id)

            async def _kill_after_commit(u: int = uid) -> None:
                # Yield so the caller's ``await db.commit()`` lands first —
                # enqueue_kill_user refuses non-limited users.
                await asyncio.sleep(0.15)
                await kick_freeze_user(u, remote_timeout=14.0, force=True)

            asyncio.create_task(
                _kill_after_commit(), name=f"astra-kill-{uid}"
            )
        except Exception:  # noqa: BLE001
            pass
    return True


def _on_hold_duration_seconds(user: User) -> int:
    try:
        return max(0, int(getattr(user, "on_hold_expire_duration", 0) or 0))
    except (TypeError, ValueError):
        return 0


def _note_hold_signal(user: User, res: AdapterResult | None) -> None:
    """Record first-connect evidence from any remote onto the user object.

    Activation itself happens in activate_on_hold_if_used; this only flags that
    Marzban / PasarGuard / Rebecca / Sanaei / Astra already started (traffic,
    online_at, or a converted positive expire).
    """
    if user.status != UserStatus.on_hold or res is None or not res.success:
        return
    st = (res.remote_status or "").strip().lower()
    exp = int(res.remote_expire or 0)
    online = int(res.online_at or 0)
    used = int(res.used_traffic or 0)
    raw = res.raw if isinstance(res.raw, dict) else {}
    if not st and raw.get("status"):
        st = str(raw.get("status") or "").strip().lower()
    if exp <= 0 and raw:
        exp = coerce_unix_ts(raw.get("expire") or raw.get("expiryTime"))
    if online <= 0 and raw:
        online = coerce_unix_ts(
            raw.get("online_at") or raw.get("onlineAt") or raw.get("last_online")
        )
    now = int(time.time())
    activated = used > 0 or online > 0
    if st in ("active", "limited", "expired") and (used > 0 or online > 0 or exp > 0):
        activated = True
    if exp > now:
        activated = True
        prev = int(getattr(user, "_hold_remote_expire", 0) or 0)
        if prev <= 0 or exp < prev:
            setattr(user, "_hold_remote_expire", exp)
    if activated:
        setattr(user, "_hold_remote_activated", True)


async def activate_on_hold_if_used(db: AsyncSession, user: User) -> bool:
    """Start the expire clock on first connect — same timestamp on every panel.

    on_hold stores duration (seconds) with expire=0. First traffic OR a remote
    that already self-activated (Marzban/PG/Rebecca online_at, Sanaei converted
    expiryTime, Astra node usage) flips status to active and sets one expire.
    A later sync_modify pushes that absolute deadline to ALL remotes so unused
    configs of this subscription start the same clock.
    """
    if user.status != UserStatus.on_hold:
        return False
    duration = _on_hold_duration_seconds(user)
    if duration <= 0:
        return False
    used = int(user.used_traffic or 0)
    if used <= 0:
        for a in user.panel_accounts or []:
            if a.status == PanelAccountStatus.deleted:
                continue
            if int(getattr(a, "used_traffic", 0) or 0) > 0:
                used = 1
                break
    remote_hit = bool(getattr(user, "_hold_remote_activated", False))
    remote_expire = 0
    try:
        remote_expire = max(0, int(getattr(user, "_hold_remote_expire", 0) or 0))
    except (TypeError, ValueError):
        remote_expire = 0
    if used <= 0 and not remote_hit and remote_expire <= 0:
        return False
    now = int(time.time())
    expire_at = now + duration
    # A remote that already converted on_hold keeps the earliest real deadline
    # so unused panels match the panel the user actually connected to.
    if remote_expire > now:
        expire_at = min(expire_at, remote_expire)
        if expire_at < now + 60:
            expire_at = now + duration
    user.status = UserStatus.active
    user.expire = expire_at
    user.on_hold_expire_duration = 0
    await db.flush()
    logger.info(
        "on_hold activate user=%s expire=%s duration=%ss remote_expire=%s used=%s",
        user.username,
        user.expire,
        duration,
        remote_expire or 0,
        used,
    )
    return True


async def sync_all_astra_traffic(db: AsyncSession | None = None) -> int:
    """Pull Xray stats for every active Astra panel.

    Each panel uses its own short session so concurrent quota/usage writers
    cannot deadlock on ``panels.meta`` updates.
    """
    from app.core.database import AsyncSessionLocal
    from app.services import astra_node as astra_node_svc

    async with AsyncSessionLocal() as list_db:
        result = await list_db.execute(
            select(Panel.id).where(
                Panel.type == PanelType.astra,
                Panel.is_active.is_(True),
            )
        )
        panel_ids = [int(x) for (x,) in result.all()]

    n = 0
    for pid in panel_ids:
        try:
            async with AsyncSessionLocal() as session:
                panel = (
                    await session.execute(select(Panel).where(Panel.id == pid))
                ).scalar_one_or_none()
                if panel is None:
                    continue
                await astra_node_svc.sync_traffic_from_xray(
                    session, panel, rebuild_on_limit=False
                )
                await session.commit()
                n += 1
        except Exception:  # noqa: BLE001
            logger.debug("astra traffic sync failed panel=%s", pid, exc_info=True)
    return n


async def _freeze_pasarguard_limited_accounts(
    *,
    per_panel_limit: int = 250,
    concurrency: int = 20,
    wall: float = 35.0,
) -> tuple[int, int]:
    """Panel-scoped PasarGuard disable for limited/expired users.

    Much faster than per-user sync_modify (one /disabled call, no group resolve).
    This is what actually stops leftover traffic on panels like moji.fusetea.
    """
    from app.core.database import AsyncSessionLocal
    from app.services.panel_usage_bulk import QUOTA_FROZEN_MARK

    t0 = time.monotonic()
    ok_n = 0
    fail_n = 0
    async with AsyncSessionLocal() as db:
        panels = list(
            (
                await db.execute(
                    select(Panel).where(
                        Panel.is_active.is_(True),
                        Panel.type == PanelType.pasarguard,
                    )
                )
            ).scalars().all()
        )
    for panel in panels:
        if time.monotonic() - t0 > wall:
            break
        async with AsyncSessionLocal() as db:
            panel_row = await db.get(Panel, int(panel.id))
            if panel_row is None or not panel_row.is_active:
                continue
            rows = list(
                (
                    await db.execute(
                        select(PanelAccount, User)
                        .join(User, User.id == PanelAccount.user_id)
                        .where(
                            PanelAccount.panel_id == int(panel.id),
                            User.status.in_(
                                (UserStatus.limited, UserStatus.expired)
                            ),
                            PanelAccount.status.in_(
                                (
                                    PanelAccountStatus.active,
                                    PanelAccountStatus.error,
                                    PanelAccountStatus.pending,
                                )
                            ),
                            # Skip already-confirmed freezes in SQL (not after LIMIT)
                            (PanelAccount.error_message.is_(None))
                            | (PanelAccount.error_message != QUOTA_FROZEN_MARK),
                        )
                        # Bleeders first: highest raw usage before id order
                        .order_by(
                            PanelAccount.used_traffic.desc().nullslast(),
                            User.id.desc(),
                        )
                        .limit(max(1, int(per_panel_limit)))
                    )
                ).all()
            )
            targets = list(rows)
            if not targets:
                continue
            # Skip whole panel if admin write is known-blocked (avoid hammering)
            meta0 = dict(panel_row.meta or {})
            if meta0.get("pg_admin_write_blocked"):
                # Re-check occasionally via first target only
                adapter_chk = get_adapter(panel_row)
                try:
                    probe = await adapter_chk.test_connection()  # type: ignore[attr-defined]
                    if not probe.success and "محدود" in (probe.error or ""):
                        fail_n += len(targets)
                        for acc, _u in targets:
                            acc.status = PanelAccountStatus.error
                            acc.error_message = (
                                "ادمین پنل پاسارگاد محدود شده — قطع کاربر ممکن نیست "
                                "(حجم ادمین پنل را زیاد کنید)"
                            )
                        await db.commit()
                        continue
                    if probe.success:
                        meta0.pop("pg_admin_write_blocked", None)
                        meta0.pop("pg_admin_write_blocked_at", None)
                        meta0.pop("pg_admin_write_blocked_err", None)
                        panel_row.meta = meta0
                except Exception:
                    fail_n += len(targets)
                    continue
                finally:
                    try:
                        await adapter_chk.close()  # type: ignore[attr-defined]
                    except Exception:
                        pass
            adapter = get_adapter(panel_row)
            sem = asyncio.Semaphore(max(1, concurrency))

            async def _one(acc: PanelAccount, user: User) -> bool:
                async with sem:
                    uname = (acc.remote_username or user.username or "").strip()
                    hint = (acc.remote_id or "").strip()
                    try:
                        uid = await adapter._resolve_numeric_user_id(
                            uname, hint=hint or None
                        )
                        if uid is None:
                            return False
                        # A reset or renewal can finish while this batch waits for I/O.
                        async with AsyncSessionLocal() as check:
                            eligible = await check.scalar(
                                select(User).join(PanelAccount, PanelAccount.user_id == User.id)
                                .where(User.id == user.id,
                                       User.status.in_((UserStatus.limited, UserStatus.expired)),
                                       PanelAccount.id == acc.id,
                                       PanelAccount.panel_id == panel_row.id,
                                       PanelAccount.status != PanelAccountStatus.deleted,
                                       PanelAccount.remote_username == acc.remote_username,
                                       PanelAccount.remote_id == acc.remote_id)
                            )
                        if eligible is None or not may_freeze(eligible):
                            return False
                        res = await adapter._set_disabled_by_id(uid, True)  # type: ignore[attr-defined]
                        if res.success:
                            acc.remote_id = str(uid)
                            acc.status = PanelAccountStatus.active
                            acc.error_message = QUOTA_FROZEN_MARK
                            acc.last_sync_at = datetime.now(timezone.utc)
                            return True
                        err_l = (res.error or "").lower()
                        if (
                            "admin is limited" in err_l
                            or "write actions blocked" in err_l
                        ):
                            meta = dict(panel_row.meta or {})
                            meta["pg_admin_write_blocked"] = True
                            meta["pg_admin_write_blocked_at"] = datetime.now(
                                timezone.utc
                            ).isoformat()
                            panel_row.meta = meta
                            acc.status = PanelAccountStatus.error
                            acc.error_message = (
                                "ادمین پنل پاسارگاد محدود شده — قطع کاربر ممکن نیست "
                                "(حجم ادمین پنل را زیاد کنید)"
                            )
                            return False
                        acc.status = PanelAccountStatus.error
                        acc.error_message = (
                            f"خاموش‌سازی پاسارگاد ناموفق: {res.error or 'unknown'}"
                        )
                        return False
                    except Exception as exc:  # noqa: BLE001
                        acc.status = PanelAccountStatus.error
                        acc.error_message = (
                            str(exc).strip() or exc.__class__.__name__
                        )[:300]
                        return False

            results = await asyncio.gather(
                *[_one(a, u) for a, u in targets],
                return_exceptions=True,
            )
            for r in results:
                if r is True:
                    ok_n += 1
                else:
                    fail_n += 1
            try:
                await db.commit()
            except Exception:  # noqa: BLE001
                logger.debug("pg freeze commit failed panel=%s", panel.id, exc_info=True)
            try:
                await adapter.close()  # type: ignore[attr-defined]
            except Exception:
                pass
    return ok_n, fail_n


_FREEZE_INFLIGHT: set[int] = set()
_FREEZE_KICK_LOCK: asyncio.Lock | None = None


def _freeze_kick_lock() -> asyncio.Lock:
    global _FREEZE_KICK_LOCK
    if _FREEZE_KICK_LOCK is None:
        _FREEZE_KICK_LOCK = asyncio.Lock()
    return _FREEZE_KICK_LOCK


async def kick_freeze_user(
    user_id: int, *, remote_timeout: float = 10.0, force: bool = False
) -> None:
    """Deduped freeze — Worker fast-lane KILL_USER AND local remotes.

    180s per-user cooldown (shared with ``enqueue_kill_user``) stops /sub
    auto-refresh from re-disabling 32 panels every few seconds. Pass
    ``force=True`` to bypass (heal / admin).
    """
    uid = int(user_id)
    try:
        from app.services.worker_commands import kill_on_cooldown

        if not force and kill_on_cooldown(uid):
            return
    except Exception:  # noqa: BLE001
        pass
    async with _freeze_kick_lock():
        if uid in _FREEZE_INFLIGHT:
            return
        _FREEZE_INFLIGHT.add(uid)

    async def _run() -> None:
        try:
            try:
                from app.services.worker_commands import enqueue_kill_user

                await enqueue_kill_user(uid, force=force)
            except Exception:  # noqa: BLE001
                logger.debug("kill-user enqueue failed user=%s", uid, exc_info=True)
            # Local / non-leased panels + backup path for worker remotes.
            # Thorough (not freeze_fast): one short miss must not leave live
            # configs after اتمام حجم — retry until accounts are marked frozen.
            await _freeze_quota_users(
                [uid],
                remote_timeout=max(float(remote_timeout), 14.0),
                concurrency=4,
                wall=60.0,
                thorough=True,
            )
        except Exception:  # noqa: BLE001
            logger.debug("kick freeze failed user_id=%s", uid, exc_info=True)
        finally:
            _FREEZE_INFLIGHT.discard(uid)

    try:
        asyncio.create_task(_run(), name=f"astra-freeze-{uid}")
    except Exception:  # noqa: BLE001
        _FREEZE_INFLIGHT.discard(uid)


async def _freeze_quota_users(
    user_ids: list[int],
    *,
    remote_timeout: float = 8.0,
    concurrency: int = 2,
    wall: float = 45.0,
    thorough: bool = False,
    pending_only: bool = False,
) -> tuple[int, int]:
    """Disable every remote config for exhausted users (PasarGuard /disabled first).

    ``thorough=True`` (kill /sub / heal): multi-attempt sync_modify + second
    pass for accounts still missing ASTRA_QUOTA_FROZEN. Fast wave uses
    freeze_fast for bulk quota-watch; never leave live remotes after اتمام حجم.
    """
    from app.core.database import AsyncSessionLocal
    from app.services.panel_usage_bulk import QUOTA_FROZEN_MARK
    from app.services.users import load_user

    ids = list(dict.fromkeys(int(x) for x in user_ids if x))
    if not ids:
        return 0, 0
    sem = asyncio.Semaphore(max(1, min(int(concurrency), 8)))
    ok_n = 0
    fail_n = 0

    async def _one(uid: int) -> bool:
        async with sem:
            uname = ""
            async with AsyncSessionLocal() as db:
                result = await db.execute(select(User).where(User.id == uid))
                user = result.scalar_one_or_none()
                if not user:
                    return True
                if not may_freeze(user):
                    return True
                uname = str(user.username or "")
                await db.rollback()
            # Session closed → pool slot free during the slow remote path.
            async with AsyncSessionLocal() as db:
                user = await load_user(db, uname)
                if user is None:
                    return True
                if not may_freeze(user):
                    return True
                targets = None
                if pending_only:
                    targets = {
                        int(a.panel_id) for a in user.panel_accounts
                        if a.status != PanelAccountStatus.deleted
                        and a.error_message != QUOTA_FROZEN_MARK
                    }
                    if not targets:
                        return True
                await sync_modify_user(
                    db,
                    user,
                    only_panel_ids=targets,
                    remote_timeout=max(
                        float(remote_timeout), 14.0 if thorough else 8.0
                    ),
                    skip_nginx_sync=True,
                    # Thorough cut: 3 attempts per remote. Fast wave for
                    # bulk watch still uses freeze_fast.
                    freeze_fast=not thorough,
                )
                try:
                    await db.commit()
                except Exception:  # noqa: BLE001
                    try:
                        await db.rollback()
                    except Exception:  # noqa: BLE001
                        pass

            if not thorough:
                return True

            # Second pass: anything still without FROZEN mark → force again.
            async with AsyncSessionLocal() as db:
                user = await load_user(db, uname)
                if user is None:
                    return True
                if user.status not in (
                    UserStatus.limited,
                    UserStatus.expired,
                    UserStatus.disabled,
                ):
                    return True
                leftover = [
                    a
                    for a in (user.panel_accounts or [])
                    if a.status
                    in (
                        PanelAccountStatus.active,
                        PanelAccountStatus.error,
                        PanelAccountStatus.pending,
                    )
                    and not (a.error_message or "").startswith(QUOTA_FROZEN_MARK)
                ]
                if not leftover:
                    return True
                await sync_modify_user(
                    db,
                    user,
                    remote_timeout=max(float(remote_timeout), 18.0),
                    skip_nginx_sync=True,
                    freeze_fast=False,
                    only_panel_ids={int(a.panel_id) for a in leftover},
                )
                try:
                    await db.commit()
                except Exception:  # noqa: BLE001
                    try:
                        await db.rollback()
                    except Exception:  # noqa: BLE001
                        pass
                return True

    tasks = [asyncio.create_task(_one(uid)) for uid in ids]
    done, pending = await asyncio.wait(tasks, timeout=wall)
    for t in pending:
        t.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
        fail_n += len(pending)
    for t in done:
        try:
            if t.result():
                ok_n += 1
            else:
                fail_n += 1
        except Exception:  # noqa: BLE001
            fail_n += 1
    return ok_n, fail_n


async def _quota_pull_users(
    user_ids: list[int],
    *,
    deadline: float,
    stats: dict[str, int],
    flipped_ids: list[int],
    activate_ids: list[int],
) -> list[int]:
    """Pull all remotes for each user, apply coeffs, enforce, return new flips."""
    from app.core.database import AsyncSessionLocal

    extra_flip: list[int] = []
    lock = asyncio.Lock()

    async def _one(uid: int) -> None:
        if time.monotonic() > deadline:
            return
        try:
            async with _USAGE_SYNC_GATE:
                used, activated, changed, _st = await refresh_usage_pool_safe(
                    int(uid), force=True, quick=True
                )
                if used < 0:
                    return
                async with lock:
                    stats["usage_pulled"] += 1
                    if activated and int(uid) not in activate_ids:
                        activate_ids.append(int(uid))
                    if changed and int(uid) not in flipped_ids:
                        flipped_ids.append(int(uid))
                        extra_flip.append(int(uid))
                        stats["flipped"] += 1
                async with AsyncSessionLocal() as db:
                    user = (
                        await db.execute(select(User).where(User.id == int(uid)))
                    ).scalar_one_or_none()
                    if user is None:
                        return
                    if user.status in (
                        UserStatus.limited,
                        UserStatus.expired,
                        UserStatus.disabled,
                    ):
                        async with lock:
                            if int(user.id) not in flipped_ids:
                                flipped_ids.append(int(user.id))
                            if int(user.id) not in extra_flip:
                                extra_flip.append(int(user.id))
                        try:
                            await sync_modify_user(
                                db,
                                user,
                                remote_timeout=10.0,
                                skip_nginx_sync=True,
                                freeze_fast=True,
                            )
                            await db.commit()
                        except Exception:  # noqa: BLE001
                            logger.debug(
                                "immediate freeze failed user_id=%s",
                                uid,
                                exc_info=True,
                            )
                    elif (
                        int(user.data_limit or 0) > 0
                        and int(user.used_traffic or 0)
                        >= int(int(user.data_limit or 0) * 0.80)
                    ):
                        try:
                            await sync_modify_user(
                                db,
                                user,
                                remote_timeout=12.0,
                                skip_nginx_sync=True,
                            )
                            await db.commit()
                        except Exception:  # noqa: BLE001
                            logger.debug(
                                "near-limit cap push failed user_id=%s",
                                uid,
                                exc_info=True,
                            )
        except Exception:  # noqa: BLE001
            logger.debug("usage pull failed user_id=%s", uid, exc_info=True)

    await asyncio.gather(*[_one(int(uid)) for uid in user_ids])
    return extra_flip


async def run_quota_watch_cycle() -> dict[str, int]:
    """Scalable quota loop: bulk panel sync → priority pulls → freeze.

    Designed for large installs (100k–1M+ subs): never ORM-scan thousands of
    users each cycle. Bulk GET /api/users keeps counters accurate; exhausted
    users are frozen on every remote in the same cycle.
    """
    from app.core.database import AsyncSessionLocal
    from app.services import panel_usage_bulk as bulk_usage

    t0 = time.monotonic()
    try:
        await heal_users_missing_panel_accounts(limit_users=40)
    except Exception:  # noqa: BLE001
        logger.debug("quota-watch missing-account heal skipped", exc_info=True)

    stats = {
        "astra_panels": 0,
        "checked": 0,
        "flipped": 0,
        "freeze_ok": 0,
        "freeze_fail": 0,
        "usage_pulled": 0,
        "bulk_listed": 0,
        "bulk_dirty": 0,
    }
    flipped_ids: list[int] = []
    activate_ids: list[int] = []

    # --- Phase 0: live /sub clients first (accurate while downloading) ---
    recent_sub_ids: list[int] = []
    try:
        from datetime import datetime, timedelta, timezone

        from app.models.user_analytics import UserUsageState

        since = datetime.now(timezone.utc) - timedelta(minutes=20)
        async with AsyncSessionLocal() as db:
            recent_sub_ids = [
                int(uid)
                for (uid,) in (
                    await db.execute(
                        select(UserUsageState.user_id)
                        .where(UserUsageState.last_sub_fetch_at.is_not(None))
                        .where(UserUsageState.last_sub_fetch_at >= since)
                        .order_by(UserUsageState.last_sub_fetch_at.desc())
                        .limit(50)
                    )
                ).all()
            ]
    except Exception:  # noqa: BLE001
        logger.debug("quota-watch recent sub list failed", exc_info=True)

    priority_ids = list(
        dict.fromkeys(take_live_usage_priority(300.0, 24) + recent_sub_ids)
    )[:20]
    # Drop expired/disabled / wall-clock-expired before remote usage pulls.
    if priority_ids:
        try:
            from sqlalchemy import or_

            now_ts = int(time.time())
            async with AsyncSessionLocal() as db:
                live = (
                    await db.execute(
                        select(User.id).where(
                            User.id.in_(priority_ids),
                            User.status.in_(
                                (
                                    UserStatus.active,
                                    UserStatus.on_hold,
                                    UserStatus.limited,
                                )
                            ),
                            or_(
                                User.expire == 0,
                                User.expire.is_(None),
                                User.expire > now_ts,
                            ),
                        )
                    )
                ).all()
                priority_ids = [int(r[0]) for r in live][:12]
                await db.rollback()
        except Exception:  # noqa: BLE001
            priority_ids = priority_ids[:12]
    extra_flip = await _quota_pull_users(
        priority_ids,
        deadline=t0 + 18.0,
        stats=stats,
        flipped_ids=flipped_ids,
        activate_ids=activate_ids,
    )
    if extra_flip:
        ok_n, fail_n = await _freeze_quota_users(extra_flip)
        stats["freeze_ok"] += ok_n
        stats["freeze_fail"] += fail_n

    # --- Phase 0.5: time-expired MUST freeze remotes (no usage pull needed) ---
    # Volume exhaustion is caught by bulk sync; wall-clock expire was only
    # flipped when someone pulled usage — remotes stayed online for days.
    try:
        time_flipped = await bulk_usage.flip_time_expired_users(limit=250)
        if time_flipped:
            stats["flipped"] += len(time_flipped)
            flipped_ids.extend(time_flipped)
            logger.info(
                "quota-watch time-expired flipped=%s", len(time_flipped)
            )
    except Exception:  # noqa: BLE001
        time_flipped = []
        logger.warning("quota-watch time-expire flip failed", exc_info=True)
    try:
        expired_need = await bulk_usage.find_expired_needing_freeze_ids(limit=150)
    except Exception:  # noqa: BLE001
        expired_need = []
    expire_freeze_ids = list(dict.fromkeys(list(time_flipped or []) + expired_need))[
        :100
    ]
    if expire_freeze_ids:
        ok_n, fail_n = await _freeze_quota_users(
            expire_freeze_ids,
            remote_timeout=10.0,
            concurrency=6,
            wall=30.0,
        )
        stats["freeze_ok"] += ok_n
        stats["freeze_fail"] += fail_n

    # --- Phase 1: local Astra Xray (isolated sessions — no meta deadlocks) ---
    try:
        stats["astra_panels"] = await sync_all_astra_traffic()
    except Exception:  # noqa: BLE001
        logger.debug("quota-watch astra sync failed", exc_info=True)

    # --- Phase 2: bulk Marzban/PasarGuard/Rebecca /api/users (scales) ---
    try:
        bulk = await bulk_usage.sync_panels_bulk_rotate(max_panels=8)
        stats["bulk_listed"] = int(bulk.get("listed") or 0)
        stats["bulk_dirty"] = int(bulk.get("dirty") or 0)
        stats["checked"] += int(bulk.get("dirty") or 0)
        stats["flipped"] += int(bulk.get("flipped") or 0)
    except Exception:  # noqa: BLE001
        logger.warning("quota-watch bulk sync failed", exc_info=True)

    # --- Phase 2.5: recount lagging + raw-over → flip limited (DB-only) ---
    # Fixes stuck used_traffic and users whose panel meters already exceed limit.
    try:
        catchup = await bulk_usage.recount_and_flip_exhausted(
            limit=600, concurrency=6
        )
        stats["checked"] += int(catchup.get("lagging") or 0) + int(
            catchup.get("raw_over") or 0
        )
        stats["flipped"] += int(catchup.get("flipped") or 0)
        catchup_flip = int(catchup.get("flipped") or 0)
        if catchup_flip or int(catchup.get("exhausted") or 0):
            exhausted_now = await bulk_usage.find_exhausted_user_ids(limit=150)
            if exhausted_now:
                flipped_ids.extend(exhausted_now)
                ok_n, fail_n = await _freeze_quota_users(
                    exhausted_now[:80],
                    remote_timeout=8.0,
                    concurrency=10,
                    wall=24.0,
                )
                stats["freeze_ok"] += ok_n
                stats["freeze_fail"] += fail_n
    except Exception:  # noqa: BLE001
        logger.warning("quota-watch recount/flip catchup failed", exc_info=True)

    # --- Phase 2c: limited/expired with remotes still enabled → force KILL ---
    try:
        cut = await bulk_usage.heal_exhausted_and_unfrozen(limit=250)
        if int(cut.get("kill") or 0) or int(cut.get("flipped") or 0):
            stats["flipped"] += int(cut.get("flipped") or 0)
            logger.warning(
                "quota-watch exhausted-unfrozen flipped=%s kill=%s unfrozen=%s",
                cut.get("flipped"),
                cut.get("kill"),
                cut.get("unfrozen"),
            )
    except Exception:  # noqa: BLE001
        logger.warning("quota-watch exhausted-unfrozen heal failed", exc_info=True)

    # --- Phase 3a0: pending meters with traffic → active, then shrink inflated used ---
    try:
        pend = await bulk_usage.activate_pending_with_usage(limit=2000)
        if int(pend.get("promoted") or 0):
            logger.info(
                "quota-watch pending→active promoted=%s",
                pend.get("promoted"),
            )
    except Exception:  # noqa: BLE001
        logger.warning("quota-watch pending activate failed", exc_info=True)
    try:
        recon = await bulk_usage.reconcile_inflated_used_traffic(
            limit=1200, gap_bytes=30 * 1024 * 1024
        )
        stats["flipped"] += int(recon.get("reactivated") or 0)
        if int(recon.get("shrunk") or 0):
            logger.info(
                "quota-watch reconcile_inflated shrunk=%s reactivated=%s",
                recon.get("shrunk"),
                recon.get("reactivated"),
            )
    except Exception:  # noqa: BLE001
        logger.warning("quota-watch inflate reconcile failed", exc_info=True)

    # --- Phase 3a: false «اتمام حجم» (limited but used < limit) → active + unfreeze ---
    try:
        false_lim = await bulk_usage.find_false_limited_user_ids(limit=80)
    except Exception:  # noqa: BLE001
        false_lim = []
    if false_lim:
        try:
            healed = await bulk_usage.recount_users_usage(false_lim, concurrency=8)
            stats["flipped"] += len(healed)
            # Push remotes for anyone now active again (unfreeze)
            reactivate = []
            async with AsyncSessionLocal() as db:
                for uid in false_lim:
                    u = await db.get(User, int(uid))
                    if u is not None and u.status == UserStatus.active:
                        reactivate.append(int(uid))
            for uid in reactivate[:40]:
                try:
                    async with AsyncSessionLocal() as db:
                        result = await db.execute(
                            select(User)
                            .where(User.id == uid)
                            .options(
                                selectinload(User.panel_accounts).selectinload(
                                    PanelAccount.panel
                                )
                            )
                        )
                        user = result.scalar_one_or_none()
                        if user is None or user.status != UserStatus.active:
                            continue
                        await sync_modify_user(
                            db,
                            user,
                            remote_timeout=20.0,
                            skip_nginx_sync=True,
                        )
                        await db.commit()
                        stats["freeze_ok"] += 1
                except Exception:  # noqa: BLE001
                    stats["freeze_fail"] += 1
                    logger.debug(
                        "quota-watch unfreeze failed user_id=%s", uid, exc_info=True
                    )
        except Exception:  # noqa: BLE001
            logger.warning("quota-watch false-limited heal failed", exc_info=True)

    # --- Phase 3a2: active + remain but remotes still ASTRA_QUOTA_FROZEN ---
    try:
        stuck_frozen = await bulk_usage.find_active_needing_unfreeze_ids(limit=40)
    except Exception:  # noqa: BLE001
        stuck_frozen = []
    for uid in stuck_frozen:
        try:
            async with AsyncSessionLocal() as db:
                result = await db.execute(
                    select(User)
                    .where(User.id == int(uid))
                    .options(
                        selectinload(User.panel_accounts).selectinload(
                            PanelAccount.panel
                        )
                    )
                )
                user = result.scalar_one_or_none()
                if user is None or user.status != UserStatus.active:
                    continue
                await sync_modify_user(
                    db,
                    user,
                    remote_timeout=20.0,
                    skip_nginx_sync=True,
                )
                await db.commit()
                stats["freeze_ok"] += 1
                logger.info(
                    "quota-watch unfreeze stuck-frozen user=%s id=%s",
                    user.username,
                    uid,
                )
        except Exception:  # noqa: BLE001
            stats["freeze_fail"] += 1
            logger.debug(
                "quota-watch stuck-frozen unfreeze failed user_id=%s",
                uid,
                exc_info=True,
            )

    # --- Phase 3b: PasarGuard panel-scoped disable (fast) + per-user freeze ---
    try:
        pg_ok, pg_fail = await _freeze_pasarguard_limited_accounts(
            per_panel_limit=220,
            concurrency=18,
            wall=32.0,
        )
        stats["freeze_ok"] += pg_ok
        stats["freeze_fail"] += pg_fail
    except Exception:  # noqa: BLE001
        logger.warning("quota-watch pasarguard freeze pass failed", exc_info=True)

    try:
        exhausted = await bulk_usage.find_exhausted_user_ids(limit=120)
    except Exception:  # noqa: BLE001
        exhausted = []
    try:
        need_freeze = await bulk_usage.find_limited_needing_freeze_ids(limit=120)
    except Exception:  # noqa: BLE001
        need_freeze = []
    # Prefer already-queued expire freezes; still retry leftovers each cycle.
    freeze_ids = list(
        dict.fromkeys(flipped_ids + exhausted + need_freeze + expire_freeze_ids)
    )[:90]
    if freeze_ids:
        # Ensure status is limited before freeze push
        try:
            more = await bulk_usage.recount_users_usage(freeze_ids, concurrency=8)
            freeze_ids = list(dict.fromkeys(freeze_ids + more))
            stats["flipped"] += len(more)
        except Exception:  # noqa: BLE001
            pass
        ok_n, fail_n = await _freeze_quota_users(
            freeze_ids, remote_timeout=8.0, concurrency=12, wall=28.0
        )
        stats["freeze_ok"] += ok_n
        stats["freeze_fail"] += fail_n

    # --- Phase 4: near-limit + on_hold targeted pulls ---
    try:
        near_ids = await bulk_usage.find_near_limit_user_ids(limit=40)
    except Exception:  # noqa: BLE001
        near_ids = []
    hold_ids: list[int] = []
    try:
        async with AsyncSessionLocal() as db:
            hold_ids = [
                int(x)
                for (x,) in (
                    await db.execute(
                        select(User.id)
                        .where(User.status == UserStatus.on_hold)
                        .order_by(User.id.desc())
                        .limit(30)
                    )
                ).all()
            ]
    except Exception:  # noqa: BLE001
        pass

    already = set(priority_ids) | set(freeze_ids)
    pull_ids = [
        uid
        for uid in dict.fromkeys(near_ids + hold_ids)
        if uid not in already
    ][:8]
    if pull_ids and time.monotonic() - t0 < 50.0:
        more_flip = await _quota_pull_users(
            pull_ids,
            deadline=t0 + 58.0,
            stats=stats,
            flipped_ids=flipped_ids,
            activate_ids=activate_ids,
        )
        if more_flip:
            ok_n, fail_n = await _freeze_quota_users(more_flip)
            stats["freeze_ok"] += ok_n
            stats["freeze_fail"] += fail_n

    if time.monotonic() - t0 < 55.0:
        for uid in list(dict.fromkeys(activate_ids))[:6]:
            if time.monotonic() - t0 > 60.0:
                break
            try:
                async with AsyncSessionLocal() as db:
                    result = await db.execute(
                        select(User)
                        .where(User.id == uid)
                        .options(
                            selectinload(User.panel_accounts).selectinload(
                                PanelAccount.panel
                            )
                        )
                    )
                    user = result.scalar_one_or_none()
                    if not user or user.status != UserStatus.active:
                        continue
                    await sync_modify_user(
                        db,
                        user,
                        remote_timeout=1.2,
                        skip_nginx_sync=True,
                        freeze_fast=True,
                    )
                    await db.commit()
            except Exception:  # noqa: BLE001
                logger.warning(
                    "on_hold activate push failed user_id=%s", uid, exc_info=True
                )

    return stats


async def recount_group_usage_local(db: AsyncSession, group_id: int) -> list[int]:
    """Apply live GroupPanel coefficients to Astra used_traffic (no remote I/O).

    Formula: used_astra = Σ (panel_account.raw × coeff of that account's group×panel).
    Returns user ids whose quota status flipped (limited/expired/active).
    """
    ug = await db.execute(select(UserGroup.user_id).where(UserGroup.group_id == group_id))
    user_ids = [row[0] for row in ug.all()]
    if not user_ids:
        return []

    from app.services.group_configs import sample_username_for_group

    sample = sample_username_for_group(group_id)
    # populate_existing: after parallel delete workers commit, this session must
    # not reuse stale panel_accounts collections that omit deleted meters.
    result = await db.execute(
        select(User)
        .where(User.id.in_(user_ids))
        .options(selectinload(User.panel_accounts))
        .execution_options(populate_existing=True)
    )
    users = [u for u in result.scalars().unique().all() if u.username != sample]
    if not users:
        return []

    ug_all = await db.execute(
        select(UserGroup).where(UserGroup.user_id.in_([int(u.id) for u in users]))
    )
    gids_by_user: dict[int, list[int]] = {}
    all_gids: set[int] = set()
    for row in ug_all.scalars().all():
        uid = int(row.user_id)
        gid = int(row.group_id)
        gids_by_user.setdefault(uid, []).append(gid)
        all_gids.add(gid)

    claims: dict[tuple[int, int], float] = {}
    if all_gids:
        gp_rows = await db.execute(
            select(GroupPanel).where(GroupPanel.group_id.in_(list(all_gids)))
        )
        for link in gp_rows.scalars().all():
            claims[(int(link.panel_id), int(link.group_id))] = coefficient_from_config(
                link.config if isinstance(link.config, dict) else {}
            )

    flipped: list[int] = []
    for user in users:
        accounts = list(user.panel_accounts or [])
        user_gids = gids_by_user.get(int(user.id), [])
        account_coeffs: dict[int, float] = {}
        for account in accounts:
            gid = getattr(account, "group_id", None)
            if gid is not None:
                account_coeffs[account.id] = _norm_coeff(
                    claims.get((int(account.panel_id), int(gid)), 1.0)
                )
            else:
                best = 1.0
                found = False
                for gg in user_gids:
                    val = claims.get((int(account.panel_id), int(gg)))
                    if val is None:
                        continue
                    if not found or val > best:
                        best = val
                        found = True
                account_coeffs[account.id] = _norm_coeff(best)
        _assign_user_used_traffic(
            user, await _weighted_total(accounts, account_coeffs)
        )
        if await enforce_user_quota(db, user):
            flipped.append(int(user.id))
    await db.flush()
    logger.info(
        "group %s local coeff recount users=%s flipped=%s",
        group_id,
        len(users),
        len(flipped),
    )
    return flipped


async def category_group_ids(db: AsyncSession, category_id: int) -> list[int]:
    """Enabled sales groups currently in a category (stable id order)."""
    from app.models.group import Group

    rows = await db.execute(
        select(Group.id)
        .where(
            Group.category_id == int(category_id),
            Group.is_disabled.is_(False),
        )
        .order_by(Group.id.asc())
    )
    return [int(r[0]) for r in rows.all() if r[0] is not None]


async def apply_user_group_membership(
    db: AsyncSession,
    user: User,
    wanted_group_ids: list[int],
) -> bool:
    """Replace user groups + remotes to match ``wanted_group_ids``.

    Same safety as admin edit: delete remotes for removed groups first, then
    rewrite membership, provision new panels, hydrate links. Does NOT reset
    used_traffic / coeff anchors — only membership changes.

    ``wanted_group_ids=[]`` clears every group: remotes deleted, UserGroup wiped
    (needed when the last enabled group leaves a bound category).

    Returns True if membership actually changed.
    """
    from sqlalchemy import delete as sa_delete

    uid = int(user.id)
    uname = str(getattr(user, "username", "") or f"#{uid}")

    ordered: list[int] = []
    seen: set[int] = set()
    for raw in wanted_group_ids:
        try:
            gid = int(raw)
        except (TypeError, ValueError):
            continue
        if gid in seen:
            continue
        seen.add(gid)
        ordered.append(gid)

    ug = await db.execute(
        select(UserGroup.group_id)
        .where(UserGroup.user_id == uid)
        .order_by(UserGroup.sort_order.asc(), UserGroup.id.asc())
    )
    old_order = [int(row[0]) for row in ug.all() if row[0] is not None]
    if old_order == ordered:
        return False

    old_set = set(old_order)
    removed = sorted(old_set - set(ordered))

    if removed:
        # thorough remote cut (not fast) so main-panel configs actually leave
        results = await sync_delete_user_group_accounts(
            db, user, removed, fast=False
        )
        failed = [r for r in results if not r.get("ok")]
        if failed:
            # Soft: keep going for category bulk sync — log and skip hard fail
            # Local rows are still marked deleted; used_traffic is preserved.
            logger.warning(
                "category membership delete remotes partial user=%s failed=%s",
                uname,
                len(failed),
            )

    await db.execute(sa_delete(UserGroup).where(UserGroup.user_id == uid))
    for i, gid in enumerate(ordered):
        db.add(UserGroup(user_id=uid, group_id=gid, sort_order=i))
    await db.flush()

    added = [g for g in ordered if g not in old_set]
    if added:
        panels = await resolve_panels_for_groups(db, added)
        if panels:
            # Longer wait so category-bound adds actually land remotes/links
            # before the next user (was default ~2.5s → thin pending subs).
            await provision_users_now(db, [user], panels, wait=14.0)
            try:
                await db.refresh(user)
            except Exception:  # noqa: BLE001
                reloaded = await db.get(User, uid)
                if reloaded is not None:
                    user = reloaded
            try:
                await retry_failed_accounts(db, user)
            except Exception:  # noqa: BLE001
                logger.warning(
                    "membership retry after add user=%s failed",
                    uname,
                    exc_info=True,
                )
    try:
        from app.api.subscription import invalidate_user_feed_cache

        invalidate_user_feed_cache(uid)
    except Exception:  # noqa: BLE001
        pass
    return True


def _is_transient_db_err(exc: BaseException) -> bool:
    msg = str(exc or "").lower()
    return any(
        needle in msg
        for needle in (
            "connection is closed",
            "connectiondoesnotexist",
            "pendingrollback",
            "server closed the connection",
            "connection was closed",
            "cannot call",
            "connection reset",
            "too many connections",
            "deadlock detected",
            "serialization failure",
        )
    )


async def deprovision_group_from_all_users(
    db: AsyncSession, group_id: int
) -> dict:
    """Cut this sales group's configs from every sub, then wipe UserGroup rows.

    Commits the local cut on its own short transaction (with one retry) so an
    intermittent DB blip does not 500 «حذف گروه» after the sub is already
    empty. Remote panel delete runs in background with real timeouts.

    Must run BEFORE the Group row is deleted — PanelAccount.group_id is SET NULL
    by FK and would otherwise skip remote cleanup.
    """
    from app.api.subscription import invalidate_user_feed_cache
    from app.core.database import AsyncSessionLocal
    from sqlalchemy import delete as sa_delete
    from sqlalchemy import update as sa_update

    gid = int(group_id)
    uids: list[int] = []
    cut_ids: list[int] = []
    last_exc: BaseException | None = None

    for attempt in range(2):
        try:
            # Own session — never leave the request session half-flushed.
            async with AsyncSessionLocal() as sdb:
                ug = await sdb.execute(
                    select(UserGroup.user_id)
                    .where(UserGroup.group_id == gid)
                    .distinct()
                )
                pa = await sdb.execute(
                    select(PanelAccount.user_id)
                    .where(
                        PanelAccount.group_id == gid,
                        PanelAccount.status != PanelAccountStatus.deleted,
                    )
                    .distinct()
                )
                uids = sorted(
                    {
                        int(r[0])
                        for r in list(ug.all()) + list(pa.all())
                        if r[0] is not None
                    }
                )

                cut_result = await sdb.execute(
                    sa_update(PanelAccount)
                    .where(
                        PanelAccount.group_id == gid,
                        PanelAccount.status != PanelAccountStatus.deleted,
                    )
                    .values(
                        links=[],
                        links_by_group={},
                        status=PanelAccountStatus.deleted,
                        error_message=None,
                    )
                    .returning(PanelAccount.id)
                )
                cut_ids = [int(r[0]) for r in cut_result.all()]

                await sdb.execute(
                    sa_delete(UserGroup).where(UserGroup.group_id == gid)
                )
                await sdb.commit()
            last_exc = None
            break
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt == 0 and _is_transient_db_err(exc):
                logger.warning(
                    "deprovision-group=%s transient db — retry: %s",
                    gid,
                    _exc_msg(exc),
                )
                await asyncio.sleep(0.35)
                continue
            raise

    if last_exc is not None:
        raise last_exc

    # Expire request-session caches so later deletes see committed state.
    try:
        await db.rollback()
    except Exception:  # noqa: BLE001
        pass

    try:
        if uids:
            invalidate_user_feed_cache(*uids)
    except Exception:  # noqa: BLE001
        pass

    if uids or cut_ids:
        try:
            asyncio.create_task(
                _bg_after_group_deprovision(uids, cut_ids),
                name=f"astra-cut-g{gid}",
            )
        except RuntimeError:
            await _bg_after_group_deprovision(uids, cut_ids)

    stats = {"users": len(uids), "ok": len(cut_ids), "fail": 0}
    logger.info(
        "deprovision-group=%s users=%s local=%s remote-bg=%s",
        gid,
        stats["users"],
        stats["ok"],
        len(cut_ids),
    )
    return stats


async def _bg_after_group_deprovision(
    user_ids: list[int], account_ids: list[int]
) -> None:
    """Recount banked meters, cut/disable remotes, freeze limited leftovers."""
    uids = [int(x) for x in user_ids if x]
    if uids:
        from app.core.database import AsyncSessionLocal

        try:
            async with AsyncSessionLocal() as db:
                for uid in uids:
                    try:
                        user = await db.get(User, int(uid))
                        if user is not None:
                            await recount_user_used_traffic(db, user)
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "deprovision-group bg recount failed user_id=%s",
                            uid,
                            exc_info=True,
                        )
                        try:
                            await db.rollback()
                        except Exception:  # noqa: BLE001
                            pass
                try:
                    await db.commit()
                except Exception:  # noqa: BLE001
                    try:
                        await db.rollback()
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001
            logger.exception("deprovision-group bg recount wave failed")

    if account_ids:
        await _bg_cut_remote_accounts(account_ids)

    # Quota-exhausted users: remaining remotes must stay frozen/off.
    if uids:
        from app.core.database import AsyncSessionLocal

        try:
            async with AsyncSessionLocal() as db:
                for uid in uids:
                    try:
                        result = await db.execute(
                            select(User)
                            .where(User.id == int(uid))
                            .options(
                                selectinload(User.panel_accounts).selectinload(
                                    PanelAccount.panel
                                )
                            )
                        )
                        user = result.scalars().unique().first()
                        if user is None:
                            continue
                        await enforce_user_quota(db, user)
                        if user.status in (
                            UserStatus.limited,
                            UserStatus.expired,
                            UserStatus.disabled,
                        ):
                            await sync_modify_user(
                                db,
                                user,
                                skip_nginx_sync=True,
                                freeze_fast=True,
                                remote_timeout=8,
                            )
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "deprovision-group bg freeze user_id=%s failed",
                            uid,
                            exc_info=True,
                        )
                        try:
                            await db.rollback()
                        except Exception:  # noqa: BLE001
                            pass
                try:
                    await db.commit()
                except Exception:  # noqa: BLE001
                    try:
                        await db.rollback()
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001
            logger.exception("deprovision-group bg freeze wave failed")


async def _bg_cut_remote_accounts(account_ids: list[int]) -> None:
    """Delete or disable remotes in parallel after Astra dropped sub links.

    Timeouts must be real (not ~1s) — short budgets left live ghosts on the
    main panel while the admin UI already said the group was deleted.
    """
    from app.core.database import AsyncSessionLocal
    from app.services.ops_progress import bump_job, finish_job_id, start_job

    ids = [int(x) for x in account_ids if x]
    if not ids:
        return
    job_id = start_job(
        "delete_remotes",
        f"حذف از پنل‌ها ({len(ids)} اکانت)",
        total=len(ids),
        message="در حال حذف/خاموش‌سازی اکانت‌ها از پنل اصلی…",
    )
    sem = asyncio.Semaphore(min(48, max(8, len(ids))))
    ok_n = 0
    fail_n = 0
    ok_lock = asyncio.Lock()

    async def _one(aid: int) -> None:
        nonlocal ok_n, fail_n
        async with sem:
            try:
                panel = None
                uname = ""
                rid = None
                uuid_val = None
                async with AsyncSessionLocal() as db:
                    result = await db.execute(
                        select(PanelAccount)
                        .where(PanelAccount.id == aid)
                        .options(selectinload(PanelAccount.panel))
                    )
                    acc = result.scalar_one_or_none()
                    if acc is None or not acc.panel:
                        async with ok_lock:
                            ok_n += 1
                        bump_job(job_id, ok=True)
                        return
                    uname = (acc.remote_username or "").strip()
                    if not uname:
                        async with ok_lock:
                            ok_n += 1
                        bump_job(job_id, ok=True)
                        return
                    panel = _freeze_panel_for_bg(acc.panel)
                    rid = acc.remote_id or acc.remote_username
                    uuid_val = acc.uuid
                # Session closed before remote HTTP.
                ok = False
                last_err = ""
                adapter = get_adapter(panel)
                try:
                    for attempt in range(2):
                        try:
                            res = await asyncio.wait_for(
                                adapter.delete_user(uname, rid),
                                timeout=6.0,
                            )
                            if res is not None and (
                                res.success or _is_not_found_err(res.error)
                            ):
                                ok = True
                                break
                            last_err = (res.error if res else "") or last_err
                        except Exception as exc:  # noqa: BLE001
                            last_err = _exc_msg(exc) or last_err
                        if attempt == 0:
                            await asyncio.sleep(0.2)
                    if not ok:
                        payload = UserPayload(
                            username=uname,
                            status="disabled",
                            data_limit=1,
                            expire=1,
                            uuid=uuid_val,
                            config={
                                "_remote_id": (str(rid or "")).strip(),
                                "_astra_skip_nginx": True,
                            },
                        )
                        res2 = await asyncio.wait_for(
                            adapter.modify_user(payload), timeout=6.0
                        )
                        if res2 and res2.success:
                            ok = True
                        elif res2 is not None:
                            last_err = res2.error or last_err
                finally:
                    try:
                        await adapter.close()  # type: ignore[attr-defined]
                    except Exception:
                        pass
                if ok:
                    async with ok_lock:
                        ok_n += 1
                    bump_job(job_id, ok=True)
                else:
                    async with ok_lock:
                        fail_n += 1
                    bump_job(job_id, ok=False)
                    logger.warning(
                        "bg cut account=%s failed: %s",
                        aid,
                        last_err or "?",
                    )
                    try:
                        async with AsyncSessionLocal() as sdb:
                            acc2 = await sdb.get(PanelAccount, int(aid))
                            if acc2 is not None:
                                acc2.error_message = (
                                    last_err or "حذف/خاموش از پنل ناموفق"
                                )
                                await sdb.commit()
                    except Exception:  # noqa: BLE001
                        pass
            except Exception:  # noqa: BLE001
                async with ok_lock:
                    fail_n += 1
                bump_job(job_id, ok=False)
                logger.debug("bg cut account=%s failed", aid, exc_info=True)

    await asyncio.gather(*[_one(i) for i in ids], return_exceptions=True)
    finish_job_id(
        job_id,
        ok=ok_n,
        failed=fail_n,
        message=(
            f"حذف از پنل‌ها تمام شد — موفق {ok_n}"
            + (f" · ناموفق {fail_n}" if fail_n else "")
        ),
    )
    logger.info("bg cut remotes done n=%s ok=%s fail=%s", len(ids), ok_n, fail_n)


async def _users_with_exact_groups(
    db: AsyncSession, group_ids: list[int]
) -> list[User]:
    """Users whose membership is exactly ``group_ids`` (order ignored)."""
    from app.models.user import User as UserModel

    want = sorted({int(g) for g in group_ids if g is not None})
    if not want:
        return []
    # Candidates that have every wanted group
    q = (
        select(UserGroup.user_id)
        .where(UserGroup.group_id.in_(want))
        .group_by(UserGroup.user_id)
        .having(func.count(UserGroup.group_id) == len(want))
    )
    cand_ids = [int(r[0]) for r in (await db.execute(q)).all() if r[0] is not None]
    if not cand_ids:
        return []
    # Exclude anyone who also has a group outside ``want``
    extra = await db.execute(
        select(UserGroup.user_id)
        .where(
            UserGroup.user_id.in_(cand_ids),
            UserGroup.group_id.notin_(want),
        )
        .distinct()
    )
    skip = {int(r[0]) for r in extra.all() if r[0] is not None}
    keep = [i for i in cand_ids if i not in skip]
    if not keep:
        return []
    result = await db.execute(
        select(UserModel)
        .where(UserModel.id.in_(keep))
        .options(
            selectinload(UserModel.panel_accounts).selectinload(PanelAccount.panel)
        )
    )
    return list(result.scalars().unique().all())


async def _users_whose_groups_subset_of(
    db: AsyncSession, allowed: set[int]
) -> list[User]:
    """Users whose entire membership sits inside ``allowed`` (non-empty).

    Picks up existing sales users created from a category even if
    ``source_category_id`` was never set.
    """
    from app.models.user import User as UserModel

    allow = {int(g) for g in allowed if g is not None}
    if not allow:
        return []
    have = await db.execute(
        select(UserGroup.user_id)
        .where(UserGroup.group_id.in_(list(allow)))
        .distinct()
    )
    cand = [int(r[0]) for r in have.all() if r[0] is not None]
    if not cand:
        return []
    extra = await db.execute(
        select(UserGroup.user_id)
        .where(
            UserGroup.user_id.in_(cand),
            UserGroup.group_id.notin_(list(allow)),
        )
        .distinct()
    )
    skip = {int(r[0]) for r in extra.all() if r[0] is not None}
    keep = [i for i in cand if i not in skip]
    if not keep:
        return []
    result = await db.execute(
        select(UserModel)
        .where(UserModel.id.in_(keep))
        .options(
            selectinload(UserModel.panel_accounts).selectinload(PanelAccount.panel)
        )
    )
    return list(result.scalars().unique().all())


async def resync_users_for_category(
    db: AsyncSession,
    category_id: int,
    *,
    removed_group_ids: list[int] | None = None,
    added_group_ids: list[int] | None = None,
    job_id: str | None = None,
) -> int:
    """Sync existing users of this category to current groups.

    Adds new groups on remotes + sub; removes dropped groups by cutting
    remotes fast. used_traffic on retired accounts is kept so Astra quota
    does not refund.

    Includes ``source_category_id`` users and anyone whose membership is a
    subset of this category (legacy users created before the bind existed).
    """
    from app.api.subscription import invalidate_user_feed_cache
    from app.models.group import GroupCategory
    from app.models.user import User as UserModel
    from app.services.ops_progress import bump_job, finish_job_id, start_job, update_job

    cid = int(category_id)
    cat = await db.get(GroupCategory, cid)
    if cat is None:
        if job_id:
            finish_job_id(job_id, message="دسته پیدا نشد")
        return 0

    cat_name = str(getattr(cat, "name", "") or f"#{cid}")
    force_removed = sorted(
        {int(g) for g in (removed_group_ids or []) if g is not None}
    )
    added = sorted({int(g) for g in (added_group_ids or []) if g is not None})

    if not job_id:
        if added and not force_removed:
            title = f"افزودن گروه به ساب کاربران دسته «{cat_name}»"
        elif force_removed and not added:
            title = f"حذف گروه از ساب کاربران دسته «{cat_name}»"
        else:
            title = f"همگام‌سازی ساب کاربران دسته «{cat_name}»"
        job_id = start_job(
            "category_resync",
            title,
            message="در حال پیدا کردن کاربران دسته…",
        )
    else:
        update_job(job_id, message="در حال پیدا کردن کاربران دسته…")

    desired = await category_group_ids(db, cid)

    result = await db.execute(
        select(UserModel)
        .where(UserModel.source_category_id == cid)
        .options(
            selectinload(UserModel.panel_accounts).selectinload(PanelAccount.panel)
        )
    )
    def _skip_sample(u: User) -> bool:
        name = str(u.username or "")
        return name.startswith("ag") or "نمونه کانفیگ" in (u.note or "")

    users_by_id: dict[int, User] = {}
    for u in result.scalars().unique().all():
        if _skip_sample(u):
            continue
        users_by_id[int(u.id)] = u

    orbit = set(desired) | set(force_removed) | set(added)
    if orbit:
        for u in await _users_whose_groups_subset_of(db, orbit):
            if _skip_sample(u):
                continue
            if int(u.id) in users_by_id:
                continue
            other = getattr(u, "source_category_id", None)
            if other is not None and int(other) != cid:
                continue
            if other is None:
                u.source_category_id = cid
            users_by_id[int(u.id)] = u

    if added and desired:
        prev = sorted(set(desired) - set(added))
        if prev:
            for u in await _users_with_exact_groups(db, prev):
                if _skip_sample(u):
                    continue
                if int(u.id) in users_by_id:
                    continue
                if getattr(u, "source_category_id", None) is None:
                    u.source_category_id = cid
                users_by_id[int(u.id)] = u

    # Anyone already holding an enabled group of this category (source_category
    # may be unset after legacy imports / manual group edits).
    hold_scope = sorted(set(desired) | set(force_removed))
    if hold_scope:
        hold_rows = await db.execute(
            select(UserGroup.user_id)
            .where(UserGroup.group_id.in_(hold_scope))
            .distinct()
        )
        hold_ids = [int(r[0]) for r in hold_rows.all() if r[0] is not None]
        missing_hold = [i for i in hold_ids if i not in users_by_id]
        if missing_hold:
            hold_users = await db.execute(
                select(UserModel)
                .where(UserModel.id.in_(missing_hold))
                .options(
                    selectinload(UserModel.panel_accounts).selectinload(
                        PanelAccount.panel
                    )
                )
            )
            for u in hold_users.scalars().unique().all():
                if _skip_sample(u):
                    continue
                other = getattr(u, "source_category_id", None)
                if other is not None and int(other) != cid:
                    continue
                if other is None:
                    u.source_category_id = cid
                users_by_id[int(u.id)] = u

    # Persist source_category_id backfills BEFORE expunge — otherwise legacy
    # discovery never sticks and later group waves miss those buyers.
    try:
        await db.flush()
        await db.commit()
    except Exception:  # noqa: BLE001
        logger.warning(
            "category %s persist source_category backfill failed",
            cid,
            exc_info=True,
        )
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass

    # IDs only — provision_users_now calls expire_all(); holding ORM User
    # across that made category resync crash (MissingGreenlet) and abort the
    # whole wave so new groups never reached category-bound users.
    user_meta = {
        int(u.id): str(getattr(u, "username", "") or f"#{u.id}")
        for u in users_by_id.values()
    }
    user_ids = sorted(user_meta.keys())
    try:
        db.expunge_all()
    except Exception:  # noqa: BLE001
        pass

    if not user_ids:
        logger.info(
            "category %s resync — no bound users (desired=%s added=%s removed=%s)",
            cid,
            desired,
            added,
            force_removed,
        )
        if job_id:
            finish_job_id(
                job_id,
                ok=0,
                message="کاربری در این دسته برای اعمال روی ساب نبود",
            )
        return 0

    n_users = len(user_ids)
    update_job(
        job_id,
        total=n_users,
        done=0,
        message=f"{n_users} کاربر پیدا شد — شروع اعمال روی ساب…",
    )

    ok = 0
    failed = 0
    touched_gids: set[int] = set(desired) | set(force_removed) | set(added)
    touched_uids: list[int] = []
    # Never treat a remove-wave as "heal desired" — that skipped force_removed
    # deletes when membership already matched and left remotes on the sub.
    if added:
        heal_gids = list(added)
    elif force_removed:
        heal_gids = []
    else:
        heal_gids = list(desired)

    for idx, uid in enumerate(user_ids, start=1):
        uname = user_meta.get(uid, f"#{uid}")
        action = "اضافه/همگام پنل روی ساب"
        if force_removed and not desired:
            action = "حذف پنل از ساب و پنل اصلی"
        elif force_removed and not added:
            action = "حذف گروه قبلی و همگام‌سازی"
        update_job(
            job_id,
            message=f"{idx}/{n_users} · «{uname}» — {action}…",
        )
        try:
            # Clear poisoned session from a prior user failure / expire_all
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass

            result = await db.execute(
                select(UserModel)
                .where(UserModel.id == uid)
                .options(
                    selectinload(UserModel.panel_accounts).selectinload(
                        PanelAccount.panel
                    )
                )
            )
            user = result.scalars().unique().first()
            if user is None:
                bump_job(job_id, ok=True)
                continue

            # Keep category bind sticky while we sync (manual group edits may
            # have cleared it; discovery backfill alone is not enough).
            if getattr(user, "source_category_id", None) is None:
                user.source_category_id = cid

            changed = False
            # Always drive membership to exactly ``desired`` (including []).
            if await apply_user_group_membership(db, user, desired):
                changed = True
                # Finish leftovers after the longer membership provision wait.
                try:
                    await retry_failed_accounts(db, user)
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "category %s retry after membership user=%s failed",
                        cid,
                        uname,
                        exc_info=True,
                    )
            elif heal_gids:
                # Membership already matches — provision heal targets fully
                # (longer wait + retry so main-panel remotes are not left pending).
                panels = await resolve_panels_for_groups(db, heal_gids)
                if panels:
                    stats = await provision_users_now(
                        db, [user], panels, wait=14.0
                    )
                    try:
                        await retry_failed_accounts(db, user)
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "category %s retry after heal user=%s failed",
                            cid,
                            uname,
                            exc_info=True,
                        )
                    pending = int((stats or {}).get("pending") or 0)
                    err_n = int((stats or {}).get("err") or 0)
                    changed = True
                    if pending or err_n:
                        logger.info(
                            "category %s heal user=%s pending=%s err=%s",
                            cid,
                            uname,
                            pending,
                            err_n,
                        )

            # Always cut removed-group remotes (even if membership already
            # matched desired). used_traffic stays on deleted PanelAccount rows.
            if force_removed:
                await sync_delete_user_group_accounts(
                    db, user, force_removed, fast=False
                )
                changed = True

            try:
                await db.commit()
            except Exception:  # noqa: BLE001
                try:
                    await db.rollback()
                except Exception:  # noqa: BLE001
                    pass
                raise

            if changed:
                ok += 1
                touched_uids.append(uid)
            bump_job(job_id, ok=True)
        except Exception:  # noqa: BLE001
            failed += 1
            bump_job(job_id, ok=False)
            logger.exception(
                "category %s resync user_id=%s (%s) failed",
                cid,
                uid,
                uname,
            )
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass

    if touched_uids:
        invalidate_user_feed_cache(*touched_uids)

    # Local recount only — never live-pull remotes here (that refunds/inflates
    # volume after a config is cut).
    update_job(job_id, message="بازشماری مصرف گروه‌ها…")
    for gid in sorted(touched_gids):
        try:
            await recount_group_usage_local(db, gid)
        except Exception:  # noqa: BLE001
            logger.warning(
                "category %s recount group=%s failed", cid, gid, exc_info=True
            )
    try:
        await db.commit()
    except Exception:  # noqa: BLE001
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass
    processed = ok + failed
    logger.info(
        "category %s membership resync: changed=%s/%s failed=%s groups=%s added=%s",
        cid,
        ok,
        n_users,
        failed,
        desired,
        added,
    )
    done_msg = (
        f"تمام شد — {processed} از {n_users} کاربر بررسی شد"
        f" · همگام {ok}"
        + (f" · خطا {failed}" if failed else "")
    )
    if job_id:
        update_job(
            job_id,
            done=n_users,
            total=n_users,
            ok=ok,
            failed=failed,
            message=done_msg,
        )
        # Always finish here so dashboard counters are not overwritten by a
        # wrapper that only knew the «changed» return value.
        finish_job_id(job_id, ok=ok, failed=failed, message=done_msg)
    return ok


async def _bulk_cut_removed_group_panels(
    *,
    gid: int,
    removed_pids: set[int],
    ops_job_id: str | None = None,
) -> tuple[int, int]:
    """High-concurrency remote delete for every live orphan of this group.

    Local rows are retired + sub links cleared FIRST (quota banked), then remotes
    are cut in parallel without holding a DB session across HTTP — that was
    closing connections mid-wave and leaving ghosts on the main panel.
    Returns (ok, fail).
    """
    from app.core.database import AsyncSessionLocal
    from app.services.ops_progress import bump_phase, note_job_error, set_phase

    pids = {int(p) for p in removed_pids if p is not None}
    if not pids:
        return 0, 0

    jobs: list[dict] = []
    local_only = 0
    touched_uids: set[int] = set()

    async with AsyncSessionLocal() as db:
        rows = await db.execute(
            select(PanelAccount).where(
                PanelAccount.group_id == int(gid),
                PanelAccount.panel_id.in_(sorted(pids)),
                PanelAccount.status != PanelAccountStatus.deleted,
            )
        )
        accounts = list(rows.scalars().all())
        if not accounts:
            return 0, 0

        user_ids = sorted({int(a.user_id) for a in accounts if a.user_id is not None})
        sib_rows = await db.execute(
            select(PanelAccount).where(
                PanelAccount.user_id.in_(user_ids or [-1]),
                PanelAccount.panel_id.in_(sorted(pids)),
                PanelAccount.status != PanelAccountStatus.deleted,
                PanelAccount.id.notin_([int(a.id) for a in accounts] or [-1]),
            )
        )
        sib_keys: set[tuple[int, int, str]] = set()
        for s in sib_rows.scalars().all():
            uname = (s.remote_username or "").strip().lower()
            if uname:
                sib_keys.add((int(s.user_id), int(s.panel_id), uname))

        panel_ids = sorted({int(a.panel_id) for a in accounts})
        panels = {
            int(p.id): p
            for p in (
                await db.execute(select(Panel).where(Panel.id.in_(panel_ids or [-1])))
            ).scalars().all()
        }

        for a in accounts:
            uname = (a.remote_username or "").strip()
            floor = max(0, int(a.used_traffic or 0))
            a.links = []
            a.links_by_group = {}
            a.status = PanelAccountStatus.deleted
            a.error_message = None
            if floor > int(a.used_traffic or 0):
                a.used_traffic = floor
            touched_uids.add(int(a.user_id))
            key_uname = uname.lower()
            if key_uname and (int(a.user_id), int(a.panel_id), key_uname) in sib_keys:
                local_only += 1
                continue
            panel = panels.get(int(a.panel_id))
            if panel is None or not uname:
                continue
            jobs.append(
                {
                    "account_id": int(a.id),
                    "user_id": int(a.user_id),
                    "panel_id": int(a.panel_id),
                    "panel_name": str(getattr(panel, "name", "") or a.panel_id),
                    "remote_username": uname,
                    "remote_id": (a.remote_id or "").strip() or None,
                    "panel": panel,
                }
            )

        await db.commit()

        # Bank meters for touched users (fresh objects after commit)
        for uid in sorted(touched_uids):
            try:
                u = await db.get(User, int(uid))
                if u is not None:
                    await recount_user_used_traffic(db, u)
            except Exception:  # noqa: BLE001
                try:
                    await db.rollback()
                except Exception:  # noqa: BLE001
                    pass
        try:
            await db.commit()
        except Exception:  # noqa: BLE001
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass

        if ops_job_id:
            set_phase(
                ops_job_id,
                "delete",
                status="running",
                total=max(len(jobs) + local_only, 1),
                message=f"حذف سریع از پنل اصلی — {len(jobs)} ریموت…",
            )

    if touched_uids:
        try:
            from app.api.subscription import invalidate_user_feed_cache

            invalidate_user_feed_cache(*sorted(touched_uids))
        except Exception:  # noqa: BLE001
            pass

    if not jobs:
        return local_only, 0

    sem = asyncio.Semaphore(min(64, max(12, len(jobs))))
    ok_n = 0
    fail_n = 0
    ok_lock = asyncio.Lock()

    async def _remote_one(job: dict) -> None:
        nonlocal ok_n, fail_n
        async with sem:
            if group_resync_should_cancel(gid):
                return
            panel = job["panel"]
            uname = job["remote_username"]
            last_err = "حذف از پنل ناموفق بود"
            ok = False
            for attempt in range(2):
                adapter = get_adapter(panel)
                try:
                    res = await asyncio.wait_for(
                        adapter.delete_user(uname, job.get("remote_id") or uname),
                        timeout=6.0,
                    )
                    if res is not None and (res.success or _is_not_found_err(res.error)):
                        ok = True
                        break
                    if res is not None:
                        last_err = res.error or last_err
                except Exception as exc:  # noqa: BLE001
                    last_err = _exc_msg(exc) or last_err
                finally:
                    try:
                        await adapter.close()  # type: ignore[attr-defined]
                    except Exception:
                        pass
                if attempt == 0:
                    await asyncio.sleep(0.15)
            if not ok:
                # Disable fallback — still counts as cut for traffic
                adapter = get_adapter(panel)
                try:
                    payload = UserPayload(
                        username=uname,
                        status="disabled",
                        data_limit=1,
                        expire=1,
                        config={
                            "_remote_id": (job.get("remote_id") or "").strip(),
                            "_astra_skip_nginx": True,
                        },
                    )
                    res = await asyncio.wait_for(
                        adapter.modify_user(payload), timeout=6.0
                    )
                    if res and res.success:
                        ok = True
                except Exception as exc:  # noqa: BLE001
                    last_err = _exc_msg(exc) or last_err
                finally:
                    try:
                        await adapter.close()  # type: ignore[attr-defined]
                    except Exception:
                        pass
            async with ok_lock:
                if ok:
                    ok_n += 1
                else:
                    fail_n += 1
            if ops_job_id:
                bump_phase(ops_job_id, "delete", ok=ok)
                if not ok:
                    note_job_error(
                        ops_job_id,
                        f"حذف از پنل {job['panel_name']}: {last_err}",
                    )
            if not ok:
                try:
                    async with AsyncSessionLocal() as sdb:
                        acc = await sdb.get(PanelAccount, int(job["account_id"]))
                        if acc is not None:
                            acc.error_message = last_err
                            await sdb.commit()
                except Exception:  # noqa: BLE001
                    pass

    await asyncio.gather(*[_remote_one(j) for j in jobs])
    logger.info(
        "group %s bulk orphan cut panels=%s remotes=%s ok=%s fail=%s local_only=%s",
        gid,
        sorted(pids),
        len(jobs),
        ok_n,
        fail_n,
        local_only,
    )
    return ok_n + local_only, fail_n


async def resync_users_for_group(
    db: AsyncSession,
    group_id: int,
    *,
    removed_panel_ids: list[int] | None = None,
) -> int:
    """After group panel membership / coefficient / config change.

    For every user (and sample probe) in the sales group:

    1. Delete upstream accounts for panels no longer linked to this group
       (remove from panel + Astra DB — not only from the sub feed).
    2. Provision newly added panels and hydrate share links.
    3. If Astra quota is exhausted (limited/expired/disabled), freeze remotes
       so new configs stay cut like the rest of the sub.
    4. Recount weighted usage.

    Users run in a parallel pool (separate DB sessions); provision uses
    ``fast=True`` and Astra Xray rebuild runs once per panel after the wave.

    If panels change while a run is active, the wave is cancelled and restarted
    against the latest GroupPanel rows (so a quick add→remove actually removes).
    """
    gid = int(group_id)
    lock = _group_resync_lock(gid)
    seed_removed = {
        int(p) for p in (removed_panel_ids or []) if p is not None
    }
    if lock.locked() or gid in _group_resync_running:
        mark_group_resync_dirty(gid, list(seed_removed))
        logger.info("group %s resync queued restart (already running)", gid)
        return 0

    followup = False
    total_ok = 0
    async with lock:
        _group_resync_running.add(gid)
        try:
            while True:
                _group_resync_cancel.discard(gid)
                removed = set(seed_removed)
                seed_removed = set()
                removed |= _group_resync_dirty_removed.pop(gid, set())
                try:
                    await db.commit()
                except Exception:  # noqa: BLE001
                    try:
                        await db.rollback()
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    db.expire_all()
                except Exception:  # noqa: BLE001
                    pass

                n, _jid = await _resync_users_for_group_locked(
                    db,
                    gid,
                    removed_panel_ids=sorted(removed),
                )
                total_ok += int(n or 0)

                # Newer save arrived mid-run → apply again with fresh membership
                if gid in _group_resync_cancel or gid in _group_resync_dirty_removed:
                    logger.info(
                        "group %s resync restarting after mid-run panel change",
                        gid,
                    )
                    continue
                break
        except Exception:
            try:
                from app.services.ops_progress import finish_group_job

                finish_group_job(
                    gid, ok=0, failed=1, message="همگام‌سازی با خطا متوقف شد"
                )
            except Exception:  # noqa: BLE001
                pass
            raise
        finally:
            # Save that raced after the last cancel-check still needs a scrub
            if gid in _group_resync_cancel or gid in _group_resync_dirty_removed:
                followup = True
            _group_resync_running.discard(gid)
            _group_resync_cancel.discard(gid)

    if followup:
        leftover = sorted(_group_resync_dirty_removed.get(gid, set()))
        logger.info(
            "group %s resync follow-up after race leftover=%s", gid, leftover
        )
        more = await resync_users_for_group(
            db, gid, removed_panel_ids=leftover
        )
        return total_ok + int(more or 0)
    return total_ok


async def _resync_users_for_group_locked(
    db: AsyncSession,
    gid: int,
    *,
    removed_panel_ids: list[int] | None = None,
) -> tuple[int, str | None]:
    from app.core.database import AsyncSessionLocal
    from app.models.group import Group
    from app.models.group_config import GroupConfigItem
    from app.services.group_configs import (
        _get_sample_user,
        sample_username_for_group,
        sync_items_from_sample,
    )
    from app.services.ops_progress import (
        bump_phase,
        finish_group_job,
        finish_phase,
        note_job_error,
        set_phase,
        start_group_resync,
    )
    from sqlalchemy import delete

    ops_job_id: str | None = None
    # Astra panels whose remotes were cut this wave — rebuild Xray after delete.
    cut_astra_panels: set[int] = set()

    removed_hint = {int(p) for p in (removed_panel_ids or []) if p is not None}
    # Membership = all GroupPanel rows (even inactive panels keep remotes until
    # the admin actually removes the panel from the group).
    gp_ids = await db.execute(
        select(GroupPanel.panel_id).where(GroupPanel.group_id == gid)
    )
    desired_panel_ids = {int(pid) for (pid,) in gp_ids.all() if pid is not None}

    # Manual «اعمال روی ساب» often passes removed_panel_ids=[] after save —
    # discover panels that still have live rows for THIS group but left GroupPanel.
    orphan_q = select(PanelAccount.panel_id).where(
        PanelAccount.group_id == gid,
        PanelAccount.status != PanelAccountStatus.deleted,
    )
    if desired_panel_ids:
        orphan_q = orphan_q.where(
            PanelAccount.panel_id.notin_(sorted(desired_panel_ids))
        )
    orphan_rows = await db.execute(orphan_q.distinct())
    removed_hint |= {int(p) for (p,) in orphan_rows.all() if p is not None}

    # Provision only active panels (same as create-user / heal).
    targets = await resolve_panels_for_groups(db, [gid])
    # Serializable specs so worker sessions can rebuild Panel objects safely.
    panel_specs: list[tuple[int, dict, int]] = [
        (int(p.id), dict(cfg or {}), int(g)) for p, cfg, g in targets
    ]
    astra_panel_ids = {
        int(p.id) for p, _, _ in targets if getattr(p, "type", None) == PanelType.astra
    }

    group_row = await db.get(Group, gid)
    group_name = str(getattr(group_row, "name", "") or "") if group_row else ""

    # Drop admin config rows whose panel left this group
    if desired_panel_ids:
        await db.execute(
            delete(GroupConfigItem).where(
                GroupConfigItem.group_id == gid,
                GroupConfigItem.panel_id.notin_(desired_panel_ids),
            )
        )
    else:
        await db.execute(
            delete(GroupConfigItem).where(GroupConfigItem.group_id == gid)
        )
    await db.flush()

    def _stale_for_user(
        accounts: list[PanelAccount],
        still_claimed: set[int],
    ) -> list[PanelAccount]:
        """Accounts that must leave sub + (usually) the upstream panel.

        Always cut rows owned by this sales group when the panel left the group,
        even if another of the user's groups still claims the same panel
        (those keep their own PanelAccount rows).
        """
        stale: list[PanelAccount] = []
        seen_acc: set[int] = set()
        for a in accounts:
            if a.status == PanelAccountStatus.deleted:
                continue
            aid = int(a.id)
            pid = int(a.panel_id)
            agid = getattr(a, "group_id", None)
            # This group's own row for a panel no longer linked here
            if agid is not None and int(agid) == gid and pid not in desired_panel_ids:
                stale.append(a)
                seen_acc.add(aid)
                continue
            # Explicit / auto-detected remove list — this group's row always
            if pid in removed_hint and aid not in seen_acc:
                if agid is not None and int(agid) == gid:
                    stale.append(a)
                    seen_acc.add(aid)
                    continue
                # Legacy null-group row: only if no other group still needs the panel
                if agid is None and pid not in still_claimed:
                    stale.append(a)
                    seen_acc.add(aid)
                    continue
            if agid is None and pid not in still_claimed and aid not in seen_acc:
                stale.append(a)
                seen_acc.add(aid)
        return stale

    async def _user_claims(sdb: AsyncSession, user_id: int) -> set[int]:
        ug_all = await sdb.execute(
            select(UserGroup.group_id).where(UserGroup.user_id == user_id)
        )
        user_gids = [int(r[0]) for r in ug_all.all() if r[0] is not None]
        if not user_gids:
            return set()
        claim_q = await sdb.execute(
            select(GroupPanel.panel_id).where(GroupPanel.group_id.in_(user_gids))
        )
        return {int(pid) for (pid,) in claim_q.all() if pid is not None}

    async def _load_user_targets(
        sdb: AsyncSession,
    ) -> list[tuple[Panel, dict, int]]:
        if not panel_specs:
            return []
        pids = list({pid for pid, _, _ in panel_specs})
        rows = await sdb.execute(select(Panel).where(Panel.id.in_(pids or [-1])))
        by_id = {int(p.id): p for p in rows.scalars().all()}
        return [
            (by_id[pid], cfg, g)
            for pid, cfg, g in panel_specs
            if pid in by_id and bool(getattr(by_id[pid], "is_active", True))
        ]

    async def _phase_delete_user(sdb: AsyncSession, user: User) -> None:
        acc_q = await sdb.execute(
            select(PanelAccount)
            .where(PanelAccount.user_id == user.id)
            .options(selectinload(PanelAccount.panel))
        )
        accounts = list(acc_q.scalars().all())
        user.panel_accounts = accounts
        still_claimed = await _user_claims(sdb, int(user.id))
        stale = _stale_for_user(accounts, still_claimed)
        if not stale:
            return

        # Snapshot quota BEFORE cut — removing a panel must never refund volume.
        before_used = int(user.used_traffic or 0)
        raw_floor: dict[int, int] = {
            int(a.id): max(0, int(a.used_traffic or 0)) for a in stale
        }

        stale_ids = {int(a.id) for a in stale}
        keep_alive = [
            a
            for a in accounts
            if int(a.id) not in stale_ids and a.status != PanelAccountStatus.deleted
        ]

        # If another live account on the same panel shares the remote username,
        # only retire locally — deleting the upstream user would wipe the sibling.
        remote_cut: list[PanelAccount] = []
        local_only: list[PanelAccount] = []
        for a in stale:
            uname = (a.remote_username or "").strip().lower()
            if not uname:
                remote_cut.append(a)
                continue
            sibling = next(
                (
                    o
                    for o in keep_alive
                    if int(o.panel_id) == int(a.panel_id)
                    and (o.remote_username or "").strip().lower() == uname
                ),
                None,
            )
            if sibling is not None:
                local_only.append(a)
            else:
                remote_cut.append(a)

        # Sub must drop configs immediately even if remote HTTP fails
        for a in stale:
            a.links = []
            a.links_by_group = {}
        await sdb.flush()

        if remote_cut:
            outcomes = await _delete_panel_accounts_remote(
                sdb,
                user,
                remote_cut,
                clear_links_always=True,
                fast=True,
                concurrency=24,
            )
            for row in outcomes:
                pid = row.get("panel_id")
                if pid is not None:
                    try:
                        cut_astra_panels.add(int(pid))
                    except (TypeError, ValueError):
                        pass
                if row.get("ok"):
                    continue
                note_job_error(
                    ops_job_id or "",
                    (
                        f"{user.username}: حذف از پنل "
                        f"{row.get('panel_name') or row.get('panel_id')}: "
                        f"{row.get('error') or 'ناموفق'}"
                    ),
                )
            # Remember Astra panels we cut so a post-wave rebuild can flush
            # Xray even if per-delete rebuild was cancelled by timeout.
            for a in remote_cut:
                p = getattr(a, "panel", None)
                if p is not None and getattr(p, "type", None) == PanelType.astra:
                    cut_astra_panels.add(int(a.panel_id))
        for a in local_only:
            a.status = PanelAccountStatus.deleted
            a.error_message = None
            a.links = []
            a.links_by_group = {}
        # Force every stale row retired locally. used_traffic is NEVER cleared —
        # banked meters keep counting toward Astra quota after the config leaves
        # the sub (so when volume ends, remaining remotes still freeze).
        for a in stale:
            a.status = PanelAccountStatus.deleted
            a.links = []
            a.links_by_group = {}
            floor = raw_floor.get(int(a.id), 0)
            if floor > int(a.used_traffic or 0):
                a.used_traffic = floor
        await sdb.flush()
        # Bank deleted meters into user.used_traffic (monotonic — never shrinks)
        try:
            await recount_user_used_traffic(sdb, user, accounts)
        except Exception:  # noqa: BLE001
            logger.warning(
                "group %s post-cut recount failed user=%s",
                gid,
                user.username,
                exc_info=True,
            )
        if int(user.used_traffic or 0) < before_used:
            user.used_traffic = before_used
        # Keep quota freeze on leftover remotes (محدود / منقضی / غیرفعال)
        try:
            await enforce_user_quota(sdb, user)
        except Exception:  # noqa: BLE001
            logger.debug(
                "group %s post-cut enforce user=%s failed",
                gid,
                user.username,
                exc_info=True,
            )
        if user.status in (
            UserStatus.limited,
            UserStatus.expired,
            UserStatus.disabled,
        ):
            try:
                await sync_modify_user(
                    sdb,
                    user,
                    skip_nginx_sync=True,
                    freeze_fast=True,
                    remote_timeout=8,
                )
            except Exception:  # noqa: BLE001
                logger.warning(
                    "group %s post-cut freeze user=%s failed",
                    gid,
                    user.username,
                    exc_info=True,
                )
        try:
            from app.api.subscription import invalidate_user_feed_cache

            invalidate_user_feed_cache(int(user.id))
        except Exception:  # noqa: BLE001
            pass
    async def _phase_add_user(
        sdb: AsyncSession,
        user: User,
        user_targets: list[tuple[Panel, dict, int]],
        *,
        skip_rebuild: bool,
    ) -> None:
        # Only create/repair gaps for THIS group — never re-provision healthy
        # active remotes when the admin only added one new panel.
        gaps = _filter_provision_gaps(
            user, user_targets, only_group_id=gid
        )
        if gaps:
            logger.info(
                "group %s add user=%s gaps=%s/%s panels=%s",
                gid,
                user.username,
                len(gaps),
                len(user_targets),
                [int(p.id) for p, _, _ in gaps],
            )
            # Tight budget: create is parallel; expand /sub is scoped to this wave.
            gap_budget = min(55.0, max(22.0, 12.0 * len(gaps) + 10.0))
            await provision_user_on_panels(
                sdb,
                user,
                gaps,
                fast=True,
                overall_timeout=gap_budget,
                skip_astra_rebuild=skip_rebuild,
            )
        # Always expand /sub refs for this group's rows (even when create
        # already succeeded earlier and left only a subscription URL).
        try:
            await sdb.refresh(user, attribute_names=["panel_accounts"])
        except Exception:  # noqa: BLE001
            pass
        group_accs = [
            a
            for a in (user.panel_accounts or [])
            if getattr(a, "group_id", None) is not None
            and int(a.group_id) == gid
            and a.status != PanelAccountStatus.deleted
        ]
        if group_accs:
            try:
                n_exp = await expand_subscription_refs_for_accounts(
                    group_accs, timeout=12.0
                )
                if n_exp:
                    await sdb.flush()
                    try:
                        from app.api.subscription import invalidate_user_feed_cache

                        invalidate_user_feed_cache(int(user.id))
                    except Exception:  # noqa: BLE001
                        pass
            except Exception:  # noqa: BLE001
                logger.warning(
                    "group %s expand-sub user=%s failed",
                    gid,
                    user.username,
                    exc_info=True,
                )
        if user.status in (
            UserStatus.limited,
            UserStatus.expired,
            UserStatus.disabled,
        ):
            try:
                await sync_modify_user(
                    sdb,
                    user,
                    skip_nginx_sync=True,
                    freeze_fast=True,
                    remote_timeout=8,
                )
            except Exception:  # noqa: BLE001
                logger.warning(
                    "group %s freeze user=%s failed",
                    gid,
                    user.username,
                    exc_info=True,
                )

    async def _phase_retry_user(sdb: AsyncSession, user: User) -> None:
        # Expand /sub refs first — cheap and unblocks the client sub.
        try:
            group_accs = [
                a
                for a in (user.panel_accounts or [])
                if getattr(a, "group_id", None) is not None
                and int(a.group_id) == gid
                and a.status
                in (
                    PanelAccountStatus.active,
                    PanelAccountStatus.pending,
                    PanelAccountStatus.error,
                )
            ]
            if group_accs:
                n_exp = await expand_subscription_refs_for_accounts(
                    group_accs, timeout=10.0
                )
                if n_exp:
                    await sdb.flush()
                    try:
                        from app.api.subscription import invalidate_user_feed_cache

                        invalidate_user_feed_cache(int(user.id))
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001
            logger.debug(
                "group %s retry expand user=%s failed",
                gid,
                getattr(user, "username", "?"),
                exc_info=True,
            )
        # error/pending next (shorter — hard panel failures must not block apply)
        await retry_failed_accounts(
            sdb, user, group_id=gid, overall_timeout=28.0
        )
        # …then active remotes that never got share links (PasarGuard fast-create
        # + short hydrate). Without this, «اعمال پنل» leaves empty sub rows.
        try:
            await sdb.refresh(user, attribute_names=["panel_accounts"])
        except Exception:  # noqa: BLE001
            pass
        reload = await sdb.execute(
            select(User)
            .where(User.id == int(user.id))
            .options(
                selectinload(User.panel_accounts).selectinload(PanelAccount.panel)
            )
        )
        fresh = reload.scalars().unique().first() or user
        gaps = _filter_provision_gaps(
            fresh, await _load_user_targets(sdb), only_group_id=gid
        )
        if gaps:
            gap_budget = min(45.0, max(20.0, 12.0 * len(gaps) + 8.0))
            await provision_user_on_panels(
                sdb,
                fresh,
                gaps,
                fast=True,
                overall_timeout=gap_budget,
                skip_astra_rebuild=True,
            )

    # Sample probe first — keeps Configs page + hide rules panel-aligned
    sample_name = sample_username_for_group(gid)
    sample = await _get_sample_user(db, gid)
    if sample is not None:
        try:
            await _phase_delete_user(db, sample)
            await _phase_add_user(db, sample, targets, skip_rebuild=True)
            sample = await _get_sample_user(db, gid)
            group = await db.get(Group, gid)
            if sample is not None and group is not None:
                await sync_items_from_sample(db, group, sample)
            await db.commit()
        except Exception:  # noqa: BLE001
            logger.exception("group %s sample reconcile failed", gid)
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass

    ug = await db.execute(select(UserGroup.user_id).where(UserGroup.group_id == gid))
    user_ids = [int(row[0]) for row in ug.all() if row[0] is not None]

    # Category-bound buyers must be on the work list even if membership
    # insert lagged (or category resync was skipped). Align each missing
    # user to FULL category groups (not a lone UserGroup at sort 900) so
    # their sub matches every group of the sales category.
    cat_id = getattr(group_row, "category_id", None) if group_row else None
    if cat_id is not None:
        crow = await db.execute(
            select(User.id).where(User.source_category_id == int(cat_id))
        )
        cat_uids = [int(r[0]) for r in crow.all() if r[0] is not None]
        have = set(user_ids)
        missing = [uid for uid in cat_uids if uid not in have]
        if missing:
            desired_cat = await category_group_ids(db, int(cat_id))
            for uid in missing:
                try:
                    urow = await db.execute(
                        select(User)
                        .where(User.id == int(uid))
                        .options(
                            selectinload(User.panel_accounts).selectinload(
                                PanelAccount.panel
                            )
                        )
                    )
                    u = urow.scalars().unique().first()
                    if u is None:
                        continue
                    await apply_user_group_membership(db, u, desired_cat)
                    user_ids.append(int(uid))
                except Exception:  # noqa: BLE001
                    logger.warning(
                        "group %s bind category user=%s failed",
                        gid,
                        uid,
                        exc_info=True,
                    )
                    try:
                        await db.rollback()
                    except Exception:  # noqa: BLE001
                        pass
            try:
                await db.flush()
            except Exception:  # noqa: BLE001
                logger.warning(
                    "group %s bind category users flush failed n=%s",
                    gid,
                    len(missing),
                    exc_info=True,
                )
                try:
                    await db.rollback()
                except Exception:  # noqa: BLE001
                    pass
                ug2 = await db.execute(
                    select(UserGroup.user_id).where(UserGroup.group_id == gid)
                )
                user_ids = [int(row[0]) for row in ug2.all() if row[0] is not None]

    if not user_ids:
        await db.flush()
        ops_job_id = start_group_resync(
            group_id=gid, group_name=group_name, users_total=0
        )
        finish_group_job(
            gid,
            ok=0,
            failed=0,
            message=(
                "کاربری برای اعمال نبود"
                + (
                    " — اول همگام دسته را بزنید یا source_category کاربران را چک کنید"
                    if cat_id is not None
                    else ""
                )
            ),
        )
        return 0, ops_job_id

    # Stable order — newest first so recent buyers get slots sooner
    user_ids = sorted(set(user_ids), reverse=True)
    # Drop sample-probe accounts from the work list (and from progress totals)
    sample_skip: set[int] = set()
    if user_ids:
        probe_rows = await db.execute(
            select(User.id, User.username, User.note).where(User.id.in_(user_ids))
        )
        for uid, uname, note in probe_rows.all():
            name = str(uname or "")
            if (
                name == sample_name
                or name.startswith(f"ag{gid}s")
                or "نمونه کانفیگ" in (note or "")
            ):
                sample_skip.add(int(uid))
    work_ids = [uid for uid in user_ids if uid not in sample_skip]
    if not work_ids:
        ops_job_id = start_group_resync(
            group_id=gid, group_name=group_name, users_total=0
        )
        finish_group_job(gid, ok=0, failed=0, message="کاربری برای اعمال نبود")
        return 0, ops_job_id

    ops_job_id = start_group_resync(
        group_id=gid,
        group_name=group_name,
        users_total=len(work_ids),
    )

    # Fast path: cut every live orphan on removed panels in one parallel wave
    # before the per-user sync (fixes ghosts left on the main panel).
    if removed_hint:
        try:
            await _bulk_cut_removed_group_panels(
                gid=gid,
                removed_pids=set(removed_hint),
                ops_job_id=ops_job_id,
            )
        except Exception:  # noqa: BLE001
            logger.exception("group %s bulk orphan cut failed", gid)

    ok = 0
    failed = 0
    touched_uids: list[int] = []
    # Group apply must feel concurrent — 8 was far too low for panel remove/add.
    user_conc = min(48, max(8, len(work_ids)))
    user_sem = asyncio.Semaphore(user_conc)
    ok_lock = asyncio.Lock()

    def _skip_user(user: User) -> bool:
        uname = str(user.username or "")
        if uname == sample_name or uname.startswith(f"ag{gid}s"):
            return True
        if "نمونه کانفیگ" in (user.note or ""):
            return True
        return False

    async def _run_phase(
        phase_id: str,
        *,
        label_msg: str,
        handler,  # async (sdb, user) -> None
    ) -> tuple[int, int, bool]:
        """Returns (ok, fail, cancelled)."""
        phase_ok = 0
        phase_fail = 0
        cancelled = False
        set_phase(
            ops_job_id or "",
            phase_id,
            status="running",
            total=len(work_ids),
            message=label_msg,
        )

        def _transient_db_err(exc: BaseException) -> bool:
            msg = str(exc or "").lower()
            return any(
                needle in msg
                for needle in (
                    "connection is closed",
                    "connectiondoesnotexist",
                    "pendingrollback",
                    "server closed the connection",
                    "connection was closed",
                    "cannot call transaction",
                )
            )

        async def _run_one(uid: int) -> str | None:
            """Apply phase for one user. Returns username on success, else raises."""
            async with AsyncSessionLocal() as sdb:
                result = await sdb.execute(
                    select(User)
                    .where(User.id == uid)
                    .options(
                        selectinload(User.panel_accounts).selectinload(
                            PanelAccount.panel
                        )
                    )
                )
                user = result.scalars().unique().first()
                if user is None or _skip_user(user):
                    return None
                uname = str(user.username or uid)
                await handler(sdb, user)
                try:
                    await sdb.commit()
                except Exception:  # noqa: BLE001
                    try:
                        await sdb.rollback()
                    except Exception:  # noqa: BLE001
                        pass
                    raise
                return uname

        async def _worker(uid: int) -> None:
            nonlocal phase_ok, phase_fail
            if group_resync_should_cancel(gid):
                return
            async with user_sem:
                if group_resync_should_cancel(gid):
                    return
                last_exc: BaseException | None = None
                for attempt in range(2):
                    try:
                        uname = await _run_one(uid)
                        bump_phase(ops_job_id or "", phase_id, ok=True)
                        async with ok_lock:
                            phase_ok += 1
                            if uname is not None and uid not in touched_uids:
                                touched_uids.append(int(uid))
                        return
                    except Exception as exc:  # noqa: BLE001
                        last_exc = exc
                        if attempt == 0 and _transient_db_err(exc):
                            logger.warning(
                                "group %s phase=%s user_id=%s transient db — retry",
                                gid,
                                phase_id,
                                uid,
                            )
                            await asyncio.sleep(0.35)
                            continue
                        break
                bump_phase(ops_job_id or "", phase_id, ok=False)
                async with ok_lock:
                    phase_fail += 1
                brief = _exc_msg(last_exc) if last_exc is not None else "خطای ناشناخته"
                if _transient_db_err(last_exc or Exception("")):
                    brief = "قطع اتصال دیتابیس هنگام اعمال — دوباره تلاش کنید"
                note_job_error(
                    ops_job_id or "",
                    f"کاربر #{uid} · فاز {phase_id}: {brief}",
                )
                logger.exception(
                    "group %s phase=%s user_id=%s failed",
                    gid,
                    phase_id,
                    uid,
                )

        wave = max(user_conc * 4, 12)
        for start in range(0, len(work_ids), wave):
            if group_resync_should_cancel(gid):
                cancelled = True
                break
            chunk = work_ids[start : start + wave]
            await asyncio.gather(*[_worker(uid) for uid in chunk])
            await asyncio.sleep(0.02)
            if group_resync_should_cancel(gid):
                cancelled = True
                break

        finish_phase(
            ops_job_id or "",
            phase_id,
            status="done" if not cancelled else "error",
            message=(
                None
                if not cancelled
                else "قطع شد — اعمال مجدد با آخرین پنل‌های گروه…"
            ),
        )
        return phase_ok, phase_fail, cancelled

    async def _add_handler(sdb: AsyncSession, user: User) -> None:
        await _phase_add_user(
            sdb,
            user,
            await _load_user_targets(sdb),
            skip_rebuild=True,
        )

    async def _sync_handler(sdb: AsyncSession, user: User) -> None:
        # Delete then add on the same user — remotes move together without
        # waiting for the whole group to finish the delete wave first.
        await _phase_delete_user(sdb, user)
        await _phase_add_user(
            sdb,
            user,
            await _load_user_targets(sdb),
            skip_rebuild=True,
        )

    t_wave = time.monotonic()
    aborted = False

    # One wave: residual delete + add per user in parallel across the group.
    # Bulk orphan cut already removed most remotes from the main panel.
    d_ok = d_fail = 0
    a_ok, a_fail, a_cancel = await _run_phase(
        "add",
        label_msg="حذف/اضافه همزمان روی پنل اصلی و ساب…",
        handler=_sync_handler,
    )
    d_ok, d_fail = a_ok, a_fail  # progress totals — same wave
    if a_cancel:
        aborted = True
        r_ok = r_fail = 0
    else:
        # Flush Xray on Astra panels that lost clients
        if cut_astra_panels:
            try:
                from app.services import astra_node as astra_node_svc

                async with AsyncSessionLocal() as sdb:
                    for pid in sorted(cut_astra_panels):
                        if pid in desired_panel_ids:
                            continue
                        panel_row = await sdb.get(Panel, int(pid))
                        if panel_row is None:
                            continue
                        if getattr(panel_row, "type", None) != PanelType.astra:
                            continue
                        try:
                            await astra_node_svc.rebuild_xray_config(
                                sdb, panel_row, sync_nginx=False
                            )
                        except Exception:  # noqa: BLE001
                            logger.warning(
                                "group %s post-sync astra rebuild panel=%s failed",
                                gid,
                                pid,
                                exc_info=True,
                            )
                            note_job_error(
                                ops_job_id or "",
                                f"بازسازی نود آسترا پس از حذف پنل #{pid} ناموفق بود",
                            )
                    try:
                        await astra_node_svc.sync_nginx_ws_upstreams(sdb)
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "group %s post-sync nginx sync failed",
                            gid,
                            exc_info=True,
                        )
                    await sdb.commit()
            except Exception:  # noqa: BLE001
                logger.warning(
                    "group %s post-sync astra flush failed", gid, exc_info=True
                )
        r_ok, r_fail, r_cancel = await _run_phase(
            "retry",
            label_msg="تلاش مجدد خطاها / لینک‌های ناقص…",
            handler=_phase_retry_user,
        )
        if r_cancel:
            aborted = True

    ok = max(d_ok, a_ok, r_ok)
    failed = d_fail + a_fail + r_fail

    if aborted:
        finish_group_job(
            gid,
            ok=ok,
            failed=failed,
            message="قطع شد — الان با آخرین تغییرات گروه از نو اعمال می‌شود…",
        )
        logger.info(
            "group %s resync aborted mid-run for newer panel change ok=%s",
            gid,
            ok,
        )
        return ok, ops_job_id

    logger.info(
        "group %s phases done delete=%s/%s add=%s/%s retry=%s/%s elapsed=%.1fs",
        gid,
        d_ok,
        d_fail,
        a_ok,
        a_fail,
        r_ok,
        r_fail,
        time.monotonic() - t_wave,
    )

    # One Astra rebuild per panel for the whole resync (not per user)
    if astra_panel_ids and ok > 0:
        try:
            from app.services import astra_node as astra_node_svc

            async with AsyncSessionLocal() as sdb:
                for pid in sorted(astra_panel_ids):
                    panel_row = await sdb.get(Panel, int(pid))
                    if panel_row is None:
                        continue
                    try:
                        await astra_node_svc.rebuild_xray_config(
                            sdb, panel_row, sync_nginx=False
                        )
                    except Exception:  # noqa: BLE001
                        logger.warning(
                            "group %s post-resync astra rebuild panel=%s failed",
                            gid,
                            pid,
                            exc_info=True,
                        )
                try:
                    await astra_node_svc.sync_nginx_ws_upstreams(sdb)
                except Exception:  # noqa: BLE001
                    logger.debug(
                        "group %s post-resync nginx sync failed", gid, exc_info=True
                    )
                await sdb.commit()
        except Exception:  # noqa: BLE001
            logger.warning(
                "group %s post-resync astra rebuild failed", gid, exc_info=True
            )

    try:
        await recount_group_usage_local(db, gid)
    except Exception:  # noqa: BLE001
        logger.warning("group %s recount after resync failed", gid, exc_info=True)
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass
        # Parent session may be dead after long hydrate waves — recount on a fresh one.
        try:
            async with AsyncSessionLocal() as sdb:
                await recount_group_usage_local(sdb, gid)
                await sdb.commit()
        except Exception:  # noqa: BLE001
            logger.warning(
                "group %s recount retry on fresh session failed", gid, exc_info=True
            )

    if touched_uids:
        try:
            from app.api.subscription import invalidate_user_feed_cache

            invalidate_user_feed_cache(*touched_uids)
        except Exception:  # noqa: BLE001
            pass

    try:
        await db.commit()
    except Exception:  # noqa: BLE001
        logger.warning("group %s final resync commit failed", gid, exc_info=True)
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass

    # Coverage snapshot for dashboard — how many remotes still pending/error
    pending_acc = 0
    error_acc = 0
    active_acc = 0
    try:
        if work_ids and desired_panel_ids:
            cov = await db.execute(
                select(PanelAccount.status, func.count())
                .where(
                    PanelAccount.user_id.in_(work_ids),
                    PanelAccount.group_id == gid,
                    PanelAccount.status.in_(
                        (
                            PanelAccountStatus.active,
                            PanelAccountStatus.pending,
                            PanelAccountStatus.error,
                        )
                    ),
                )
                .group_by(PanelAccount.status)
            )
            for st, n in cov.all():
                nn = int(n or 0)
                if st == PanelAccountStatus.active:
                    active_acc = nn
                elif st == PanelAccountStatus.pending:
                    pending_acc = nn
                elif st == PanelAccountStatus.error:
                    error_acc = nn
    except Exception:  # noqa: BLE001
        logger.debug("group %s coverage snapshot failed", gid, exc_info=True)

    finish_msg = (
        f"تمام شد — {ok} از {len(work_ids)} کاربر"
        + (f" · خطای موج: {failed}" if failed else "")
        + f" · اکانت فعال: {active_acc}"
        + (f" · در انتظار: {pending_acc}" if pending_acc else "")
        + (f" · خطای پنل: {error_acc}" if error_acc else "")
    )
    finish_group_job(
        gid,
        ok=ok,
        failed=failed + error_acc,
        message=finish_msg,
    )

    logger.info(
        "group %s panel resync done: ok=%s failed=%s total=%s desired_panels=%s removed=%s "
        "active_acc=%s pending_acc=%s error_acc=%s",
        gid,
        ok,
        failed,
        len(work_ids),
        sorted(desired_panel_ids),
        sorted(removed_hint),
        active_acc,
        pending_acc,
        error_acc,
    )
    return ok, ops_job_id


async def sync_subscription_state(
    db: AsyncSession,
    user: User,
    *,
    force: bool = False,
    push_remotes: bool | None = None,
) -> User:
    """Usage refresh + shared-quota enforce + optional push to remotes.

    Safe under concurrent sub clients via per-user lock.

    push_remotes:
      None  → auto (blocked / multi-panel / status change / errors)
      True  → always push remaining caps
      False → never push (usage read only) — still discouraged when blocked
    """
    lock = await _lock_for_user(user.id)
    async with lock:
        await refresh_usage(db, user, force=force)
        changed = await enforce_user_quota(db, user)
        result = await db.execute(
            select(PanelAccount).where(PanelAccount.user_id == user.id)
        )
        accounts = list(result.scalars().all())
        has_err = any(a.status == PanelAccountStatus.error for a in accounts)
        if push_remotes is True:
            do_push = True
        elif push_remotes is False:
            # Still disable remotes when Astra quota is finished
            blocked = user.status in (
                UserStatus.limited,
                UserStatus.expired,
                UserStatus.disabled,
            )
            do_push = bool(changed or blocked)
        else:
            do_push = has_err or await should_push_remotes(
                db,
                user,
                accounts,
                status_changed=changed,
                force=False,
                shrink_shared_caps=True,
            )
        if do_push:
            await sync_modify_user(db, user)
        await db.flush()
        return user


async def heal_panel_after_enable(panel_id: int) -> dict:
    """
    After an Astra panel is turned back on:

    1. Find every sales group that still links this panel.
    2. Provision this panel for users (and sample probes) in those groups
       when the remote account is missing / not active.
    3. Hydrate share links so old + new subs show configs again.

    Runs in a fresh DB session (background task). Does not wipe hide rules.
    """
    from app.core.database import AsyncSessionLocal
    from app.models.group import Group, GroupPanel, UserGroup
    from app.services.group_configs import (
        _get_sample_user,
        sample_username_for_group,
        sync_items_from_sample,
    )

    stats = {"groups": 0, "users": 0, "samples": 0, "errors": 0}
    try:
        async with AsyncSessionLocal() as db:
            panel = await db.get(Panel, panel_id)
            if not panel or not panel.is_active:
                return stats

            gp = await db.execute(
                select(GroupPanel.group_id).where(GroupPanel.panel_id == panel_id)
            )
            group_ids = sorted({int(r[0]) for r in gp.all() if r[0] is not None})
            stats["groups"] = len(group_ids)
            if not group_ids:
                return stats

            for gid in group_ids:
                try:
                    targets = await resolve_panels_for_groups(db, [gid])
                    panel_targets = [
                        t for t in targets if int(t[0].id) == int(panel_id)
                    ]
                    if not panel_targets:
                        continue

                    # Sample probe first — keeps admin config list in sync
                    sample = await _get_sample_user(db, gid)
                    if sample is not None:
                        await provision_user_on_panels(db, sample, panel_targets)
                        sample = await _get_sample_user(db, gid)
                        if sample is not None:
                            group = await db.get(Group, gid)
                            if group is not None:
                                await sync_items_from_sample(db, group, sample)
                        stats["samples"] += 1

                    ug = await db.execute(
                        select(UserGroup.user_id).where(UserGroup.group_id == gid)
                    )
                    user_ids = [int(r[0]) for r in ug.all() if r[0] is not None]
                    if not user_ids:
                        await db.commit()
                        continue

                    sample_name = sample_username_for_group(gid)
                    result = await db.execute(
                        select(User)
                        .where(User.id.in_(user_ids))
                        .options(
                            selectinload(User.panel_accounts).selectinload(
                                PanelAccount.panel
                            )
                        )
                    )
                    users = [
                        u
                        for u in result.scalars().unique().all()
                        if u.username != sample_name
                        and not str(u.username or "").startswith(f"ag{gid}s")
                        and "نمونه کانفیگ" not in (u.note or "")
                    ]

                    for user in users:
                        try:
                            await provision_user_on_panels(db, user, panel_targets)
                            # Reload accounts onto user for hydrate
                            acc = await db.execute(
                                select(PanelAccount)
                                .where(PanelAccount.user_id == user.id)
                                .options(selectinload(PanelAccount.panel))
                            )
                            user.panel_accounts = list(acc.scalars().all())
                            await hydrate_share_links(db, user)
                            stats["users"] += 1
                        except Exception:  # noqa: BLE001
                            stats["errors"] += 1
                            logger.exception(
                                "heal panel=%s user=%s failed",
                                panel_id,
                                getattr(user, "username", "?"),
                            )
                            try:
                                await db.rollback()
                            except Exception:  # noqa: BLE001
                                pass
                            # re-fetch panel for next iterations after rollback
                            panel = await db.get(Panel, panel_id)
                            if not panel or not panel.is_active:
                                return stats

                    await db.commit()
                except Exception:  # noqa: BLE001
                    stats["errors"] += 1
                    logger.exception(
                        "heal panel=%s group=%s failed", panel_id, gid
                    )
                    try:
                        await db.rollback()
                    except Exception:  # noqa: BLE001
                        pass

            logger.info(
                "heal panel=%s done groups=%s users=%s samples=%s errors=%s",
                panel_id,
                stats["groups"],
                stats["users"],
                stats["samples"],
                stats["errors"],
            )
    except Exception:  # noqa: BLE001
        logger.exception("heal panel=%s fatal", panel_id)
        stats["errors"] += 1
    return stats
