"""Admin full-database backup & restore — JWT session only."""

from __future__ import annotations

import asyncio
import logging
import tempfile
from pathlib import Path

from fastapi import APIRouter, Depends, File, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import oauth2_scheme
from app.core.database import AsyncSessionLocal, engine, get_db
from app.core.schema_sync import ensure_schema
from app.core.security import decode_token
from app.models.admin import Admin
from app.seed import seed_admin
from app.services import backup as bak
from app.services import backup_telegram as tg_bak
from app.services.site_settings import refresh_cache as refresh_site_settings

logger = logging.getLogger("astra.backup.api")
router = APIRouter(tags=["Backup"])

_lock = asyncio.Lock()


class TelegramBackupSettingsIn(BaseModel):
    bot_token: str | None = Field(default=None, max_length=200)
    chat_id: str | None = Field(default=None, max_length=32)
    interval_min: int | None = Field(default=None, ge=0, le=10080)
    enabled: bool | None = None
    clear_token: bool = False


async def get_session_admin_only(
    request: Request,
    token: str | None = Depends(oauth2_scheme),
    db: AsyncSession = Depends(get_db),
) -> Admin:
    """Backup/restore is destructive — panel JWT only, never API keys."""
    if request.headers.get("X-Api-Key"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "SESSION_REQUIRED",
                "message": "بک‌آپ فقط با ورود به پنل مجاز است",
            },
        )
    auth = request.headers.get("Authorization") or ""
    if auth.lower().startswith("apikey "):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "SESSION_REQUIRED",
                "message": "بک‌آپ فقط با ورود به پنل مجاز است",
            },
        )

    bearer = token
    if not bearer and auth.lower().startswith("bearer "):
        bearer = auth[7:].strip()
    if not bearer:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")

    payload = decode_token(bearer)
    if not payload or "sub" not in payload:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")

    result = await db.execute(select(Admin).where(Admin.username == payload["sub"]))
    admin = result.scalar_one_or_none()
    if not admin or not admin.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Admin not found")
    return admin


def _http_backup_error(exc: bak.BackupError) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={"code": "BACKUP_ERROR", "message": str(exc)},
    )


@router.get("/api/admin/backup/status")
async def backup_status(
    db: AsyncSession = Depends(get_db),
    _admin: Admin = Depends(get_session_admin_only),
):
    st = bak.backup_status()
    st["cache"] = bak.backup_cache_meta()
    try:
        st["telegram"] = await tg_bak.get_telegram_backup_settings(db)
    except Exception:  # noqa: BLE001
        logger.debug("telegram backup settings read failed", exc_info=True)
        st["telegram"] = {"configured": False, "enabled": False}
    return st


@router.get("/api/admin/backup/telegram")
async def get_backup_telegram(
    db: AsyncSession = Depends(get_db),
    _admin: Admin = Depends(get_session_admin_only),
):
    return await tg_bak.get_telegram_backup_settings(db)


@router.put("/api/admin/backup/telegram")
async def put_backup_telegram(
    body: TelegramBackupSettingsIn,
    db: AsyncSession = Depends(get_db),
    _admin: Admin = Depends(get_session_admin_only),
):
    """Save Telegram bot token, numeric chat id, and schedule interval."""
    try:
        return await tg_bak.save_telegram_backup_settings(
            db,
            bot_token=body.bot_token,
            chat_id=body.chat_id,
            interval_min=body.interval_min,
            enabled=body.enabled,
            clear_token=bool(body.clear_token),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "TELEGRAM_SETTINGS_INVALID", "message": str(exc)},
        ) from exc


@router.post("/api/admin/backup/telegram/test")
async def test_backup_telegram(
    db: AsyncSession = Depends(get_db),
    _admin: Admin = Depends(get_session_admin_only),
):
    try:
        return await tg_bak.test_telegram_connection(db)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "TELEGRAM_TEST_INVALID", "message": str(exc)},
        ) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=400,
            detail={"code": "TELEGRAM_TEST_FAILED", "message": str(exc)},
        ) from exc


@router.post("/api/admin/backup/telegram/send")
async def send_backup_telegram(
    force: bool = Query(True, description="Rebuild zip before send"),
    wait: bool = Query(
        False,
        description="If true, block until send finishes; default starts in background",
    ),
    _admin: Admin = Depends(get_session_admin_only),
):
    """Build full DB backup and send to Telegram.

    Default: start in background and return immediately — poll
    ``GET /api/admin/backup/telegram`` for ``progress_*`` / ``sending``.
    """
    if _lock.locked() or tg_bak._send_lock.locked():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "BACKUP_BUSY",
                "message": "بک‌آپ/ارسال دیگری در حال اجراست",
            },
        )

    async def _run() -> dict:
        async with _lock:
            return await tg_bak.send_backup_to_telegram(
                force_rebuild=bool(force), reason="manual"
            )

    if wait:
        try:
            return await asyncio.wait_for(_run(), timeout=45 * 60)
        except asyncio.TimeoutError as exc:
            raise HTTPException(
                status_code=504,
                detail={
                    "code": "TELEGRAM_SEND_TIMEOUT",
                    "message": "زمان ساخت/ارسال بک‌آپ تمام شد",
                },
            ) from exc
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "TELEGRAM_SEND_INVALID", "message": str(exc)},
            ) from exc
        except RuntimeError as exc:
            msg = str(exc)
            code = (
                status.HTTP_409_CONFLICT
                if "در حال اجراست" in msg
                else status.HTTP_400_BAD_REQUEST
            )
            raise HTTPException(
                status_code=code,
                detail={"code": "TELEGRAM_SEND_FAILED", "message": msg},
            ) from exc
        except Exception as exc:  # noqa: BLE001
            logger.exception("telegram send endpoint failed")
            raise HTTPException(
                status_code=500,
                detail={"code": "TELEGRAM_SEND_FAILED", "message": str(exc)},
            ) from exc

    async def _bg() -> None:
        try:
            await _run()
        except Exception:  # noqa: BLE001
            logger.exception("background telegram backup failed")

    tg_bak._progress(phase="prepare", pct=1, label="صف ارسال — شروع می‌شود…")
    asyncio.create_task(_bg(), name="astra-tg-backup-manual")
    return {
        "ok": True,
        "started": True,
        "message": "ارسال شروع شد — پیشرفت را از نوار ببینید",
    }


@router.get("/api/admin/backup/prepare")
@router.post("/api/admin/backup/prepare")
async def prepare_backup(_admin: Admin = Depends(get_session_admin_only)):
    """Build a full DB zip in the background; poll until ready then download.

    Avoids Cloudflare/browser ``Failed to fetch`` while pg_dump runs on large DBs.
    """
    meta = bak.backup_cache_meta()
    if meta.get("ready"):
        return {"ok": True, "ready": True, "building": False, **meta}
    if meta.get("building") or _lock.locked():
        return {"ok": True, "ready": False, "building": True, **meta}

    async def _bg() -> None:
        async with _lock:
            try:
                await asyncio.to_thread(bak.build_backup_zip_cached)
            except Exception:  # noqa: BLE001
                logger.exception("bg backup prepare failed")

    try:
        asyncio.create_task(_bg(), name="astra-backup-prepare")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(
            status_code=500,
            detail={"code": "BACKUP_PREPARE_FAILED", "message": str(exc)},
        ) from exc
    return {"ok": True, "ready": False, "building": True, **bak.backup_cache_meta()}


@router.get("/api/admin/backup")
async def download_backup(_admin: Admin = Depends(get_session_admin_only)):
    """Download full DB backup zip (cache-first; builds once if needed)."""
    # Fast path: serve a fresh prepared zip without re-dumping.
    cached = bak.get_fresh_backup_zip()
    if cached is not None:
        path, filename, size = cached
        return FileResponse(
            path=path,
            media_type="application/zip",
            filename=filename,
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
                "Content-Length": str(size),
                "X-Astra-Backup-Format": bak.BACKUP_FORMAT,
                "X-Astra-Backup-Bytes": str(size),
                "X-Astra-Backup-Cached": "1",
            },
        )

    if _lock.locked():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "BACKUP_BUSY",
                "message": "بک‌آپ در حال آماده‌سازی است — چند ثانیه بعد دوباره دانلود کنید",
            },
        )

    async with _lock:
        try:
            meta = await asyncio.to_thread(bak.build_backup_zip_cached)
        except bak.BackupError as exc:
            raise _http_backup_error(exc) from exc
        except Exception as exc:  # noqa: BLE001
            logger.exception("Backup failed")
            raise HTTPException(
                status_code=500,
                detail={"code": "BACKUP_FAILED", "message": f"ساخت بک‌آپ ناموفق: {exc}"},
            ) from exc

        cached2 = bak.get_fresh_backup_zip()
        if cached2 is None:
            raise HTTPException(
                status_code=500,
                detail={"code": "BACKUP_FAILED", "message": "فایل بک‌آپ بعد از ساخت پیدا نشد"},
            )
        path, filename, size = cached2
        return FileResponse(
            path=path,
            media_type="application/zip",
            filename=filename or str(meta.get("filename") or bak.suggested_backup_filename()),
            headers={
                "Cache-Control": "no-store",
                "X-Accel-Buffering": "no",
                "Content-Length": str(size),
                "X-Astra-Backup-Format": bak.BACKUP_FORMAT,
                "X-Astra-Backup-Bytes": str(size),
                "X-Astra-Backup-Cached": "0",
            },
        )


@router.post("/api/admin/backup/restore")
async def restore_backup(
    files: list[UploadFile] | None = File(
        None, description="Astra backup zip, or all .partNN.zip pieces together"
    ),
    file: UploadFile | None = File(
        None, description="Legacy single-file field (same as files[0])"
    ),
    _admin: Admin = Depends(get_session_admin_only),
):
    """Replace live database with an uploaded Astra backup zip.

    Accepts one complete zip, or all Telegram ``.part01.zip`` / ``.part02.zip``
    pieces together — they are joined automatically before restore.
    """
    if _lock.locked():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "BACKUP_BUSY", "message": "عملیات بک‌آپ/بازیابی دیگری در حال اجراست"},
        )

    uploads: list[UploadFile] = []
    if files:
        uploads.extend([f for f in files if f is not None and (f.filename or "").strip()])
    if file is not None and (file.filename or "").strip():
        uploads.append(file)
    if not uploads:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "INVALID_FILE",
                "message": "فایل بک‌آپ را انتخاب کنید (یک ZIP کامل یا همهٔ بخش‌های .part)",
            },
        )

    for up in uploads:
        name = (up.filename or "").lower()
        if name and not (name.endswith(".zip") or name.endswith(".astra.zip")):
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "INVALID_FILE",
                    "message": "فقط فایل ZIP / بخش‌های .part خروجی بک‌آپ را آپلود کنید",
                },
            )

    async with _lock:
        with tempfile.TemporaryDirectory(prefix="astra-restore-") as tmp:
            work = Path(tmp)
            part_paths: list[Path] = []
            total_written = 0
            try:
                for idx, up in enumerate(uploads):
                    safe_name = Path(up.filename or f"part-{idx}.zip").name
                    dest = work / f"in-{idx:02d}-{safe_name}"
                    with dest.open("wb") as out:
                        while True:
                            chunk = await up.read(1024 * 1024)
                            if not chunk:
                                break
                            total_written += len(chunk)
                            if total_written > bak.MAX_UPLOAD_BYTES:
                                raise bak.BackupError(
                                    "حجم فایل بک‌آپ بیش از حد مجاز است (حداکثر ۲ گیگابایت)"
                                )
                            out.write(chunk)
                    part_paths.append(dest)
            finally:
                for up in uploads:
                    try:
                        await up.close()
                    except Exception:  # noqa: BLE001
                        pass

            upload_path = work / "upload.zip"
            try:
                await asyncio.to_thread(bak.join_backup_parts, part_paths, upload_path)
                db_file, manifest = await asyncio.to_thread(
                    bak.validate_and_extract_backup, upload_path, work
                )
            except bak.BackupError as exc:
                raise _http_backup_error(exc) from exc
            except Exception as exc:  # noqa: BLE001
                logger.exception("Backup validation failed")
                raise HTTPException(
                    status_code=400,
                    detail={"code": "BACKUP_INVALID", "message": f"اعتبارسنجی ناموفق: {exc}"},
                ) from exc

            # Drop pooled connections before swapping SQLite file / pg_restore
            await engine.dispose()
            try:
                safety = await asyncio.to_thread(
                    bak.restore_payload, db_file, manifest
                )
            except bak.BackupError as exc:
                await engine.dispose()
                raise _http_backup_error(exc) from exc
            except Exception as exc:  # noqa: BLE001
                logger.exception("Restore replace failed")
                await engine.dispose()
                raise HTTPException(
                    status_code=500,
                    detail={
                        "code": "RESTORE_FAILED",
                        "message": f"جایگزینی دیتابیس ناموفق: {exc}",
                    },
                ) from exc

            # Re-init schema + caches on the restored DB
            try:
                await ensure_schema()
                await seed_admin()
                async with AsyncSessionLocal() as db:
                    await refresh_site_settings(db)
            except Exception as exc:  # noqa: BLE001
                logger.exception("Post-restore init failed")
                raise HTTPException(
                    status_code=500,
                    detail={
                        "code": "RESTORE_INIT_FAILED",
                        "message": (
                            "دیتابیس جایگزین شد ولی راه‌اندازی بعدی خطا داد — "
                            f"کپی ایمنی: {getattr(safety, 'name', safety)} · {exc}"
                        ),
                    },
                ) from exc

            return {
                "ok": True,
                "message": (
                    "بازیابی کامل انجام شد (کاربران، مصرف، گروه‌ها، پنل‌ها، تنظیمات). "
                    "برای اطمینان یک‌بار از حساب خارج و دوباره وارد شوید."
                ),
                "manifest": {
                    "format": manifest.get("format"),
                    "created_at": manifest.get("created_at"),
                    "panel": manifest.get("panel"),
                    "dialect": manifest.get("dialect"),
                    "db_size": manifest.get("db_size"),
                    "app_version": manifest.get("app_version"),
                    "table_counts_highlight": manifest.get("table_counts_highlight"),
                },
                "safety_copy": getattr(safety, "name", str(safety)),
            }
