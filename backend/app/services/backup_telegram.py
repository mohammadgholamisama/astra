"""Telegram delivery for full Astra DB backups (manual + scheduled)."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import AsyncSessionLocal
from app.models.site_setting import SiteSetting
from app.services import backup as bak

logger = logging.getLogger("astra.backup.telegram")

KEY_TOKEN = "backup_tg_bot_token"
KEY_CHAT_ID = "backup_tg_chat_id"
KEY_INTERVAL = "backup_tg_interval_min"
KEY_ENABLED = "backup_tg_enabled"

# Telegram Bot API hard limit for sendDocument is 50 MiB.
_TG_MAX_BYTES = 49 * 1024 * 1024
_TG_CHUNK = 45 * 1024 * 1024
_MIN_INTERVAL = 30
_MAX_INTERVAL = 60 * 24 * 7  # 7 days
_STATE_FILE = bak.backup_cache_dir() / "telegram_state.json"

_send_lock = asyncio.Lock()
_TOKEN_RE = re.compile(r"^\d{6,12}:[A-Za-z0-9_-]{20,}$")
_CHAT_RE = re.compile(r"^-?\d{5,20}$")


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


def _read_state() -> dict[str, Any]:
    try:
        if _STATE_FILE.is_file():
            raw = json.loads(_STATE_FILE.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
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
    return {
        "configured": bool(token and chat_id),
        "bot_token_set": bool(token),
        "bot_token_masked": _mask_token(token),
        "chat_id": chat_id,
        "interval_min": interval,
        "enabled": enabled,
        "min_interval_min": _MIN_INTERVAL,
        "max_interval_min": _MAX_INTERVAL,
        "max_file_mb": int(_TG_MAX_BYTES // (1024 * 1024)),
        "last_sent_at": state.get("last_sent_at"),
        "last_ok": state.get("last_ok"),
        "last_error": state.get("last_error"),
        "last_filename": state.get("last_filename"),
        "last_bytes": state.get("last_bytes"),
        "last_parts": state.get("last_parts"),
        "sending": bool(state.get("sending")),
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
    url = f"https://api.telegram.org/bot{token}/{method}"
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


def _split_file(src: Path, chunk_size: int = _TG_CHUNK) -> list[Path]:
    size = src.stat().st_size
    if size <= _TG_MAX_BYTES:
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
                "برای چسباندن بخش‌ها:\n"
                "Linux: cat name.part* > name.zip\n"
                "Windows: copy /b name.part01.zip+name.part02.zip name.zip"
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

    async with _send_lock:
        _write_state(sending=True, last_error=None)
        try:
            async with AsyncSessionLocal() as db:
                token = await _get_setting(db, KEY_TOKEN)
                chat_id = await _get_setting(db, KEY_CHAT_ID)
                await db.rollback()
            if not token or not chat_id:
                raise ValueError("توکن ربات یا آیدی عددی تنظیم نشده")

            if force_rebuild:
                # Invalidate freshness by touching building path rebuild
                await asyncio.to_thread(bak.build_backup_zip_cached)

            path, filename, size, meta = await _ensure_fresh_zip()
            manifest = (meta.get("manifest") if isinstance(meta, dict) else None) or {}
            dialect = str(manifest.get("dialect") or bak.dialect_of())
            app_version = str(manifest.get("app_version") or bak._read_app_version())

            work_dir = bak.backup_cache_dir() / "telegram_parts"
            work_dir.mkdir(parents=True, exist_ok=True)
            # Copy to stable name for splitting (streamed; avoid loading whole zip in RAM)
            stable = work_dir / filename
            if stable.resolve() != path.resolve():
                await asyncio.to_thread(shutil.copyfile, path, stable)

            parts = await asyncio.to_thread(_split_file, stable)
            sent_ids: list[int] = []
            for i, part in enumerate(parts, start=1):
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
                        timeout=300.0,
                    )
                msg = payload.get("result") if isinstance(payload.get("result"), dict) else {}
                mid = msg.get("message_id")
                if mid is not None:
                    sent_ids.append(int(mid))

            # Cleanup parts (keep original cache zip)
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
                "message_ids": sent_ids,
                "chat_id": chat_id,
                "sent_at": _utc_now().isoformat(),
            }
            _write_state(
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
                "telegram backup sent reason=%s file=%s bytes=%s parts=%s",
                reason,
                filename,
                size,
                len(parts),
            )
            return result
        except Exception as exc:
            _write_state(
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
