"""Telegram delivery for full Astra DB backups (manual + scheduled)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
from contextlib import contextmanager, asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import AsyncSessionLocal
from app.models.site_setting import SiteSetting
from app.services import backup as bak

logger = logging.getLogger("astra.backup.telegram")

KEY_TOKEN = "backup_tg_bot_token"
KEY_CHAT_ID = "backup_tg_chat_id"
KEY_INTERVAL = "backup_tg_interval_min"
KEY_ENABLED = "backup_tg_enabled"

# Official Bot API: 50 MiB. Local Bot API (ASTRA_TELEGRAM_API_BASE): ~2 GiB.
_TG_CLOUD_MAX = 49 * 1024 * 1024
_TG_CLOUD_CHUNK = 45 * 1024 * 1024
_TG_LOCAL_MAX = 1900 * 1024 * 1024
_MIN_INTERVAL = 30
_MAX_INTERVAL = 60 * 24 * 7  # 7 days
_STATE_FILE = bak.backup_cache_dir() / "telegram_state.json"

_send_lock = asyncio.Lock()
_TOKEN_RE = re.compile(r"^\d{6,12}:[A-Za-z0-9_-]{20,}$")
_CHAT_RE = re.compile(r"^-?\d{5,20}$")


def _tg_api_base() -> str:
    raw = (os.environ.get("ASTRA_TELEGRAM_API_BASE") or "").strip().rstrip("/")
    return raw or "https://api.telegram.org"


def _tg_is_local_api() -> bool:
    base = _tg_api_base().lower()
    return "api.telegram.org" not in base


def _tg_max_bytes() -> int:
    return _TG_LOCAL_MAX if _tg_is_local_api() else _TG_CLOUD_MAX


def _tg_chunk_bytes() -> int:
    if _tg_is_local_api():
        return _TG_LOCAL_MAX
    return _TG_CLOUD_CHUNK


def _progress(
    *,
    phase: str,
    pct: int,
    label: str,
    part_i: int | None = None,
    part_n: int | None = None,
    **extra: Any,
) -> None:
    sending = extra.pop(
        "sending", phase not in ("done", "idle", "error")
    )
    _write_state(
        sending=bool(sending),
        progress_phase=phase,
        progress_pct=max(0, min(100, int(pct))),
        progress_label=label,
        progress_part_i=part_i,
        progress_part_n=part_n,
        **extra,
    )


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _mask_token(token: str) -> str:
    t = (token or "").strip()
    if len(t) < 12:
        return "••••" if t else ""
    return f"{t[:6]}…{t[-4:]}"


async def _get_setting(db: AsyncSession, key: str) -> str:
    row = await db.get(SiteSetting, key)
    return (row.value or "").strip() if row else ""


async def _set_setting(db: AsyncSession, key: str, value: str) -> None:
    val = (value or "").strip()
    row = await db.get(SiteSetting, key)
    if not val:
        if row is not None:
            await db.delete(row)
        return
    if row is None:
        db.add(SiteSetting(key=key, value=val))
    else:
        row.value = val


@contextmanager
def _delivery_guard():
    # Linux releases this lock even when a worker dies mid-upload.
    if os.name != "posix":
        yield
        return
    import fcntl
    _STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with _STATE_FILE.with_suffix(".lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Telegram backup already running") from exc
        yield


@asynccontextmanager
async def _async_delivery_guard():
    with _delivery_guard():
        yield


def _delivery_active() -> bool:
    if _send_lock.locked():
        return True
    try:
        with _delivery_guard():
            return False
    except (RuntimeError, OSError):
        return True


def _read_state() -> dict[str, Any]:
    try:
        if _STATE_FILE.is_file():
            raw = json.loads(_STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                if raw.get("sending") and not _delivery_active():
                    raw.update(sending=False, progress_phase="idle", progress_pct=0,
                               progress_label="")
                return raw
    except Exception:  # noqa: BLE001
        pass
    return {}


def _write_state(**fields: Any) -> None:
    try:
        bak.backup_cache_dir().mkdir(parents=True, exist_ok=True)
        cur = _read_state()
        cur.update(fields)
        cur["updated_at"] = _utc_now().isoformat()
        _STATE_FILE.write_text(
            json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:  # noqa: BLE001
        logger.debug("telegram state write failed", exc_info=True)


def normalize_bot_token(raw: str) -> str:
    token = (raw or "").strip()
    if token.lower().startswith("bot"):
        token = token[3:].strip()
    if not token:
        raise ValueError("توکن ربات خالی است")
    if len(token) > 200:
        raise ValueError("توکن ربات خیلی بلند است")
    if not _TOKEN_RE.match(token):
        raise ValueError(
            "فرمت توکن نامعتبر است — از BotFather مثل 123456:AA… کپی کنید"
        )
    return token


def normalize_chat_id(raw: str) -> str:
    cid = (raw or "").strip().replace(" ", "")
    if not cid:
        raise ValueError("آیدی عددی تلگرام خالی است")
    if cid.startswith("@"):
        raise ValueError("فقط آیدی عددی بفرستید (نه @username)")
    if not _CHAT_RE.match(cid):
        raise ValueError("آیدی عددی نامعتبر است — مثلاً 123456789")
    return cid


def normalize_interval_min(raw: int | str | None) -> int:
    try:
        n = int(raw or 0)
    except (TypeError, ValueError) as exc:
        raise ValueError("بازه زمانی باید عدد دقیقه باشد") from exc
    if n < 0:
        raise ValueError("بازه زمانی منفی مجاز نیست")
    if n == 0:
        return 0
    if n < _MIN_INTERVAL:
        raise ValueError(f"حداقل بازه {_MIN_INTERVAL} دقیقه است")
    if n > _MAX_INTERVAL:
        raise ValueError(f"حداکثر بازه {_MAX_INTERVAL} دقیقه است")
    return n


async def get_telegram_backup_settings(db: AsyncSession) -> dict[str, Any]:
    token = await _get_setting(db, KEY_TOKEN)
    chat_id = await _get_setting(db, KEY_CHAT_ID)
    interval_raw = await _get_setting(db, KEY_INTERVAL)
    enabled_raw = await _get_setting(db, KEY_ENABLED)
    try:
        interval = int(interval_raw or 0)
    except ValueError:
        interval = 0
    enabled = enabled_raw in ("1", "true", "yes", "on")
    if interval <= 0:
        enabled = False
    state = _read_state()
    max_b = _tg_max_bytes()
    return {
        "configured": bool(token and chat_id),
        "bot_token_set": bool(token),
        "bot_token_masked": _mask_token(token),
        "chat_id": chat_id,
        "interval_min": interval,
        "enabled": enabled,
        "min_interval_min": _MIN_INTERVAL,
        "max_interval_min": _MAX_INTERVAL,
        "max_file_mb": int(max_b // (1024 * 1024)),
        "local_api": _tg_is_local_api(),
        "last_sent_at": state.get("last_sent_at"),
        "last_ok": state.get("last_ok"),
        "last_error": state.get("last_error"),
        "last_filename": state.get("last_filename"),
        "last_bytes": state.get("last_bytes"),
        "last_parts": state.get("last_parts"),
        "sending": bool(state.get("sending")),
        "progress_phase": state.get("progress_phase") or ("sending" if state.get("sending") else "idle"),
        "progress_pct": int(state.get("progress_pct") or 0),
        "progress_label": state.get("progress_label") or "",
        "progress_part_i": state.get("progress_part_i"),
        "progress_part_n": state.get("progress_part_n"),
    }


async def save_telegram_backup_settings(
    db: AsyncSession,
    *,
    bot_token: str | None = None,
    chat_id: str | None = None,
    interval_min: int | None = None,
    enabled: bool | None = None,
    clear_token: bool = False,
) -> dict[str, Any]:
    if clear_token:
        await _set_setting(db, KEY_TOKEN, "")
    elif bot_token is not None and bot_token.strip():
        await _set_setting(db, KEY_TOKEN, normalize_bot_token(bot_token))

    if chat_id is not None:
        cid = chat_id.strip()
        if cid:
            await _set_setting(db, KEY_CHAT_ID, normalize_chat_id(cid))
        else:
            await _set_setting(db, KEY_CHAT_ID, "")

    if interval_min is not None:
        await _set_setting(db, KEY_INTERVAL, str(normalize_interval_min(interval_min)))

    # Resolve enabled after interval is known
    cur_interval = normalize_interval_min(
        await _get_setting(db, KEY_INTERVAL) or "0"
    )
    if enabled is not None:
        want = bool(enabled) and cur_interval > 0
        await _set_setting(db, KEY_ENABLED, "1" if want else "0")
    elif cur_interval <= 0:
        await _set_setting(db, KEY_ENABLED, "0")

    await db.commit()
    return await get_telegram_backup_settings(db)


async def _tg_api(
    token: str,
    method: str,
    *,
    data: dict[str, Any] | None = None,
    files: dict[str, Any] | None = None,
    timeout: float = 120.0,
) -> dict[str, Any]:
    url = f"{_tg_api_base()}/bot{token}/{method}"
    async with httpx.AsyncClient(timeout=timeout) as client:
        if files:
            res = await client.post(url, data=data or {}, files=files)
        else:
            res = await client.post(url, json=data or {})
    try:
        payload = res.json()
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"پاسخ نامعتبر تلگرام ({res.status_code})") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("پاسخ نامعتبر تلگرام")
    if not payload.get("ok"):
        desc = payload.get("description") or payload.get("error_code") or res.text
        raise RuntimeError(f"خطای تلگرام: {desc}")
    return payload


async def test_telegram_connection(db: AsyncSession) -> dict[str, Any]:
    token = await _get_setting(db, KEY_TOKEN)
    chat_id = await _get_setting(db, KEY_CHAT_ID)
    if not token or not chat_id:
        raise ValueError("اول توکن ربات و آیدی عددی را ذخیره کنید")
    me = await _tg_api(token, "getMe", timeout=20.0)
    result = me.get("result") if isinstance(me.get("result"), dict) else {}
    uname = result.get("username") or ""
    text = (
        "✅ اتصال بک‌آپ Astra برقرار است.\n"
        f"ربات: @{uname}\n"
        f"زمان: {_utc_now().strftime('%Y-%m-%d %H:%M:%S')} UTC"
    )
    await _tg_api(
        token,
        "sendMessage",
        data={"chat_id": chat_id, "text": text},
        timeout=30.0,
    )
    return {
        "ok": True,
        "bot_username": uname,
        "bot_id": result.get("id"),
        "chat_id": chat_id,
        "message": f"پیام تست به {chat_id} ارسال شد",
    }


def _split_file(src: Path, *, max_bytes: int, chunk_size: int) -> list[Path]:
    size = src.stat().st_size
    if size <= max_bytes:
        return [src]
    parts: list[Path] = []
    with src.open("rb") as f:
        idx = 1
        while True:
            blob = f.read(chunk_size)
            if not blob:
                break
            part = src.parent / f"{src.stem}.part{idx:02d}{src.suffix}"
            part.write_bytes(blob)
            parts.append(part)
            idx += 1
    return parts


def _caption(
    *,
    filename: str,
    size: int,
    part_i: int | None,
    part_n: int | None,
    dialect: str,
    app_version: str,
) -> str:
    mb = size / (1024 * 1024)
    lines = [
        "🗄️ بک‌آپ کامل Astra",
        f"📦 {filename}",
        f"💾 {mb:.1f} MB · {dialect} · v{app_version or '?'}",
        f"🕒 {_utc_now().strftime('%Y-%m-%d %H:%M')} UTC",
        "شامل: کاربران، پنل‌ها، گروه‌ها، ورکرها، مصرف، تنظیمات، API Key، آنالیتیکس",
    ]
    if part_n and part_n > 1 and part_i:
        lines.append(f"📎 بخش {part_i}/{part_n}")
        if part_i == 1:
            lines.append(
                "بازیابی: در صفحه بک‌آپ Astra همهٔ بخش‌های .part را با هم انتخاب کنید "
                "(خودش یکی می‌شود)."
            )
    return "\n".join(lines)[:1000]


async def _ensure_fresh_zip() -> tuple[Path, str, int, dict[str, Any]]:
    """Build or reuse cache; return path, filename, bytes, manifest-ish."""
    cached = bak.get_fresh_backup_zip()
    if cached is None:
        meta = await asyncio.to_thread(bak.build_backup_zip_cached)
        cached = bak.get_fresh_backup_zip()
        if cached is None:
            raise RuntimeError(meta.get("error") or "ساخت بک‌آپ ناموفق بود")
        path, filename, size = cached
        return path, filename, size, meta
    path, filename, size = cached
    meta = bak.backup_cache_meta()
    return path, filename, size, meta


async def send_backup_to_telegram(
    *,
    force_rebuild: bool = False,
    reason: str = "manual",
) -> dict[str, Any]:
    """Build full DB zip (if needed) and deliver via Telegram Bot API."""
    if _send_lock.locked():
        raise RuntimeError("ارسال بک‌آپ تلگرام در حال اجراست — کمی صبر کنید")

    async with _send_lock, _async_delivery_guard():
        _progress(phase="prepare", pct=2, label="آماده‌سازی…", last_error=None)
        try:
            async with AsyncSessionLocal() as db:
                token = await _get_setting(db, KEY_TOKEN)
                chat_id = await _get_setting(db, KEY_CHAT_ID)
                await db.rollback()
            if not token or not chat_id:
                raise ValueError("توکن ربات یا آیدی عددی تنظیم نشده")

            max_b = _tg_max_bytes()
            chunk_b = _tg_chunk_bytes()

            if force_rebuild:
                _progress(phase="building", pct=8, label="در حال ساخت بک‌آپ کامل دیتابیس…")
                await asyncio.to_thread(bak.build_backup_zip_cached)
            else:
                _progress(phase="building", pct=12, label="بررسی اسنپ‌شات آماده…")

            path, filename, size, meta = await _ensure_fresh_zip()
            _progress(
                phase="building",
                pct=35,
                label=f"بک‌آپ آماده شد ({size / (1024 * 1024):.1f} MB)",
            )
            manifest = (meta.get("manifest") if isinstance(meta, dict) else None) or {}
            dialect = str(manifest.get("dialect") or bak.dialect_of())
            app_version = str(manifest.get("app_version") or bak._read_app_version())

            work_dir = bak.backup_cache_dir() / "telegram_parts"
            work_dir.mkdir(parents=True, exist_ok=True)
            stable = work_dir / filename
            if stable.resolve() != path.resolve():
                _progress(phase="packing", pct=42, label="آماده‌سازی فایل برای تلگرام…")
                await asyncio.to_thread(shutil.copyfile, path, stable)

            # Prefer one file when Local Bot API (or under cloud 50MB limit).
            parts = await asyncio.to_thread(
                _split_file, stable, max_bytes=max_b, chunk_size=chunk_b
            )
            if len(parts) > 1:
                _progress(
                    phase="packing",
                    pct=48,
                    label=(
                        f"حجم بیشتر از سقف تلگرام است — "
                        f"{len(parts)} بخش (در بازیابی همه را با هم انتخاب کنید)"
                    ),
                    part_i=0,
                    part_n=len(parts),
                )
                await _tg_api(
                    token,
                    "sendMessage",
                    data={
                        "chat_id": chat_id,
                        "text": (
                            f"🗄️ بک‌آپ Astra آماده است ({size / (1024 * 1024):.1f} MB)\n"
                            f"به‌خاطر سقف تلگرام در {len(parts)} بخش می‌آید.\n"
                            "برای بازیابی: در صفحه بک‌آپ همهٔ فایل‌های "
                            f".part01 تا .part{len(parts):02d} را با هم انتخاب کنید."
                        ),
                    },
                    timeout=30.0,
                )
            else:
                _progress(
                    phase="uploading",
                    pct=50,
                    label="ارسال یک‌فایلی به تلگرام…",
                    part_i=1,
                    part_n=1,
                )

            sent_ids: list[int] = []
            for i, part in enumerate(parts, start=1):
                pct = 50 + int(45 * (i - 1) / max(len(parts), 1))
                _progress(
                    phase="uploading",
                    pct=pct,
                    label=(
                        f"ارسال بخش {i}/{len(parts)} به تلگرام…"
                        if len(parts) > 1
                        else "در حال آپلود فایل به تلگرام…"
                    ),
                    part_i=i,
                    part_n=len(parts),
                )
                caption = _caption(
                    filename=filename,
                    size=size,
                    part_i=i if len(parts) > 1 else None,
                    part_n=len(parts) if len(parts) > 1 else None,
                    dialect=dialect,
                    app_version=app_version,
                )
                with part.open("rb") as fh:
                    payload = await _tg_api(
                        token,
                        "sendDocument",
                        data={"chat_id": chat_id, "caption": caption},
                        files={
                            "document": (
                                part.name if len(parts) > 1 else filename,
                                fh,
                                "application/zip",
                            )
                        },
                        timeout=600.0 if _tg_is_local_api() else 300.0,
                    )
                msg = payload.get("result") if isinstance(payload.get("result"), dict) else {}
                mid = msg.get("message_id")
                if mid is not None:
                    sent_ids.append(int(mid))

            for part in parts:
                if part.resolve() != path.resolve() and part.is_file():
                    try:
                        part.unlink()
                    except Exception:  # noqa: BLE001
                        pass
            if stable.is_file() and stable.resolve() != path.resolve():
                try:
                    stable.unlink()
                except Exception:  # noqa: BLE001
                    pass

            result = {
                "ok": True,
                "reason": reason,
                "filename": filename,
                "bytes": size,
                "parts": len(parts),
                "single_file": len(parts) == 1,
                "local_api": _tg_is_local_api(),
                "message_ids": sent_ids,
                "chat_id": chat_id,
                "sent_at": _utc_now().isoformat(),
            }
            _progress(
                phase="done",
                pct=100,
                label=(
                    "ارسال شد (یک فایل)"
                    if len(parts) == 1
                    else f"ارسال شد ({len(parts)} بخش — در بازیابی همه را با هم انتخاب کنید)"
                ),
                part_i=len(parts),
                part_n=len(parts),
                sending=False,
                last_ok=True,
                last_error=None,
                last_sent_at=result["sent_at"],
                last_filename=filename,
                last_bytes=size,
                last_parts=len(parts),
                last_reason=reason,
            )
            logger.info(
                "telegram backup sent reason=%s file=%s bytes=%s parts=%s local=%s",
                reason,
                filename,
                size,
                len(parts),
                _tg_is_local_api(),
            )
            return result
        except Exception as exc:
            _progress(
                phase="error",
                pct=0,
                label=str(exc)[:200],
                sending=False,
                last_ok=False,
                last_error=str(exc)[:500],
            )
            logger.exception("telegram backup failed reason=%s", reason)
            raise


async def telegram_backup_loop() -> None:
    """Periodic full-DB backup → Telegram when enabled."""
    await asyncio.sleep(75)
    while True:
        try:
            async with AsyncSessionLocal() as db:
                settings = await get_telegram_backup_settings(db)
                await db.rollback()
            if (
                settings.get("enabled")
                and settings.get("configured")
                and int(settings.get("interval_min") or 0) > 0
                and not settings.get("sending")
            ):
                interval_s = int(settings["interval_min"]) * 60
                last = settings.get("last_sent_at")
                due = True
                if last:
                    try:
                        ts = datetime.fromisoformat(str(last).replace("Z", "+00:00"))
                        if ts.tzinfo is None:
                            ts = ts.replace(tzinfo=timezone.utc)
                        age = (_utc_now() - ts.astimezone(timezone.utc)).total_seconds()
                        due = age >= interval_s - 15
                    except Exception:  # noqa: BLE001
                        due = True
                if due:
                    try:
                        await send_backup_to_telegram(
                            force_rebuild=True, reason="schedule"
                        )
                    except Exception:  # noqa: BLE001
                        logger.exception("scheduled telegram backup failed")
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("telegram backup loop error")
        await asyncio.sleep(60)
