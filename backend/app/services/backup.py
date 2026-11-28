"""Full panel database backup / restore — SQLite and PostgreSQL.

Zip layout (v2):
  manifest.json
  version.txt
  db/astra.db      (sqlite)  OR  db/astra.dump  (pg_dump -Fc)
  counts.json      (row counts for sanity)

v1 zip (legacy): manifest + astra.db at root — still restorable.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

from app.core.config import get_settings

logger = logging.getLogger("astra.backup")

BACKUP_FORMAT = "astra-backup-v2"
BACKUP_FORMAT_V1 = "astra-backup-v1"
DB_ENTRY_SQLITE = "db/astra.db"
DB_ENTRY_PG = "db/astra.dump"
DB_ENTRY_V1 = "astra.db"
MANIFEST_ENTRY = "manifest.json"
COUNTS_ENTRY = "counts.json"
VERSION_ENTRY = "version.txt"
SQLITE_HEADER = b"SQLite format 3\x00"
# Large Postgres dumps (full users/usage/panels)
MAX_UPLOAD_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
PG_DUMP_TIMEOUT = 60 * 30  # 30 min
PG_RESTORE_TIMEOUT = 60 * 45


class BackupError(Exception):
    """User-facing backup/restore failure."""


def _read_app_version() -> str:
    candidates = [
        Path("/opt/astra/VERSION"),
        Path(__file__).resolve().parents[3] / "VERSION",
        Path.cwd() / "VERSION",
    ]
    for p in candidates:
        try:
            if p.is_file():
                v = p.read_text(encoding="utf-8").strip().splitlines()[0].strip()
                if v:
                    return v
        except Exception:  # noqa: BLE001
            continue
    return "unknown"


def dialect_of(database_url: str | None = None) -> str:
    url = (database_url or get_settings().DATABASE_URL or "").strip().lower()
    scheme = url.split("://", 1)[0]
    if scheme == "sqlite" or scheme.startswith("sqlite+"):
        return "sqlite"
    if "postgres" in scheme:
        return "postgresql"
    return "other"


def _is_sqlite_url(url: str) -> bool:
    return dialect_of(url) == "sqlite"


def _is_postgres_url(url: str) -> bool:
    return dialect_of(url) == "postgresql"


def resolve_sqlite_path(database_url: str | None = None) -> Path:
    """Resolve filesystem path for sqlite DATABASE_URL."""
    url = database_url or get_settings().DATABASE_URL
    if not _is_sqlite_url(url):
        raise BackupError("آدرس دیتابیس SQLite نیست")

    raw = url.split(":///", 1)[-1] if ":///" in url else url.split("://", 1)[-1]
    raw = unquote(raw)
    path = Path(raw)
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    else:
        path = path.resolve()
    return path


def _pg_libpq_url(database_url: str | None = None) -> str:
    """SQLAlchemy asyncpg URL → libpq URL for pg_dump/pg_restore."""
    url = (database_url or get_settings().DATABASE_URL or "").strip()
    if not _is_postgres_url(url):
        raise BackupError("آدرس دیتابیس PostgreSQL نیست")
    for prefix in (
        "postgresql+asyncpg://",
        "postgres+asyncpg://",
        "postgresql+psycopg://",
        "postgresql+psycopg2://",
    ):
        if url.lower().startswith(prefix):
            return "postgresql://" + url[len(prefix) :]
    if url.lower().startswith("postgresql://") or url.lower().startswith("postgres://"):
        return url.replace("postgres://", "postgresql://", 1)
    raise BackupError("فرمت DATABASE_URL برای PostgreSQL نامعتبر است")


def _pg_safe_label(database_url: str | None = None) -> str:
    """host:port/db without password — for UI status."""
    try:
        libpq = _pg_libpq_url(database_url)
        p = urlparse(libpq)
        host = p.hostname or "localhost"
        port = p.port or 5432
        db = (p.path or "/").lstrip("/") or "postgres"
        user = p.username or ""
        return f"{user}@{host}:{port}/{db}" if user else f"{host}:{port}/{db}"
    except Exception:  # noqa: BLE001
        return "postgresql"


def _which(cmd: str) -> str | None:
    return shutil.which(cmd)


def _sha256_file(path: Path, chunk: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            block = f.read(chunk)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def _online_sqlite_copy(src: Path, dest: Path) -> None:
    """Consistent copy via SQLite Backup API (includes WAL pages)."""
    if not src.exists():
        raise BackupError(f"فایل دیتابیس پیدا نشد: {src}")

    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.unlink()

    src_conn = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True, timeout=60)
    try:
        dest_conn = sqlite3.connect(str(dest), timeout=60)
        try:
            src_conn.backup(dest_conn)
            dest_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            dest_conn.commit()
        finally:
            dest_conn.close()
    finally:
        src_conn.close()

    with dest.open("rb") as f:
        head = f.read(16)
    if not head.startswith(SQLITE_HEADER):
        raise BackupError("کپی دیتابیس نامعتبر است (هدر SQLite نیست)")


def _sqlite_table_counts(db_path: Path) -> dict[str, int]:
    out: dict[str, int] = {}
    conn = sqlite3.connect(str(db_path))
    try:
        tables = [
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name"
            ).fetchall()
        ]
        for name in tables:
            try:
                n = conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
                out[name] = int(n)
            except Exception:  # noqa: BLE001
                out[name] = -1
    finally:
        conn.close()
    return out


def _run(cmd: list[str], *, env: dict[str, str] | None = None, timeout: int) -> None:
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        raise BackupError(f"ابزار پیدا نشد: {cmd[0]}") from exc
    except subprocess.TimeoutExpired as exc:
        raise BackupError(f"زمان عملیات تمام شد: {cmd[0]}") from exc
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        err = err[-800:] if err else f"exit {proc.returncode}"
        raise BackupError(f"{cmd[0]} ناموفق: {err}")


def _pg_dump_to_file(dest: Path, database_url: str | None = None) -> None:
    dump = _which("pg_dump")
    if not dump:
        raise BackupError(
            "ابزار pg_dump روی سرور نصب نیست — "
            "بسته postgresql-client را نصب کنید"
        )
    libpq = _pg_libpq_url(database_url)
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.unlink()
    # Custom format: compressed, parallel-ready restore. -Z6 balances size/speed
    # for ~500MB+ panels so CF/browser do not sit idle forever.
    cmd = [
        dump,
        "--format=custom",
        "--no-owner",
        "--no-acl",
        "--compress=6",
        f"--file={dest}",
        libpq,
    ]
    env = os.environ.copy()
    # Prefer URL; also set SSL if needed via URL query
    _run(cmd, env=env, timeout=PG_DUMP_TIMEOUT)
    if not dest.exists() or dest.stat().st_size < 32:
        raise BackupError("خروجی pg_dump خالی است")


def _pg_table_counts(database_url: str | None = None) -> dict[str, int]:
    """Best-effort counts via psql (optional)."""
    psql = _which("psql")
    if not psql:
        return {}
    libpq = _pg_libpq_url(database_url)
    sql = (
        "SELECT json_object_agg(relname, n_live_tup) "
        "FROM pg_stat_user_tables;"
    )
    try:
        proc = subprocess.run(
            [psql, libpq, "-v", "ON_ERROR_STOP=1", "-t", "-A", "-c", sql],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if proc.returncode != 0:
            return {}
        raw = (proc.stdout or "").strip()
        if not raw or raw == "null":
            return {}
        data = json.loads(raw)
        if isinstance(data, dict):
            return {str(k): int(v or 0) for k, v in data.items()}
    except Exception:  # noqa: BLE001
        logger.debug("pg table counts failed", exc_info=True)
    return {}


def build_backup_zip(dest_zip: Path) -> dict[str, Any]:
    """Create zip backup at dest_zip. Returns manifest dict."""
    settings = get_settings()
    dialect = dialect_of(settings.DATABASE_URL)
    if dialect not in ("sqlite", "postgresql"):
        raise BackupError(
            "بک‌آپ فقط برای SQLite و PostgreSQL پشتیبانی می‌شود "
            f"(dialect={dialect})"
        )

    created = datetime.now(timezone.utc)
    app_version = _read_app_version()

    with tempfile.TemporaryDirectory(prefix="astra-bak-") as tmp:
        tmp_dir = Path(tmp)
        db_dir = tmp_dir / "db"
        db_dir.mkdir(parents=True, exist_ok=True)
        counts: dict[str, int] = {}

        if dialect == "sqlite":
            db_path = resolve_sqlite_path(settings.DATABASE_URL)
            db_copy = tmp_dir / DB_ENTRY_SQLITE
            db_copy.parent.mkdir(parents=True, exist_ok=True)
            _online_sqlite_copy(db_path, db_copy)
            # Counts are optional sanity — skip on huge DBs to finish before proxy timeout.
            try:
                counts = _sqlite_table_counts(db_copy)
            except Exception:  # noqa: BLE001
                counts = {}
            db_arc = DB_ENTRY_SQLITE
            source_label = db_path.name
        else:
            db_copy = tmp_dir / DB_ENTRY_PG
            _pg_dump_to_file(db_copy, settings.DATABASE_URL)
            # Best-effort; never block the zip on slow pg_stat queries.
            try:
                counts = _pg_table_counts(settings.DATABASE_URL)
            except Exception:  # noqa: BLE001
                counts = {}
            db_arc = DB_ENTRY_PG
            source_label = _pg_safe_label(settings.DATABASE_URL)

        digest = _sha256_file(db_copy)
        size = db_copy.stat().st_size

        # Core tables we care about for migration sanity (names vary slightly)
        interesting = {
            "users",
            "panel_accounts",
            "panels",
            "groups",
            "user_groups",
            "group_panels",
            "admins",
            "site_settings",
            "api_keys",
            "user_templates",
            "astra_node_clients",
            "astra_node_outbounds",
            "worker_nodes",
            "workers",
        }
        highlight = {k: counts[k] for k in sorted(counts) if k in interesting}

        manifest: dict[str, Any] = {
            "format": BACKUP_FORMAT,
            "created_at": created.isoformat(),
            "panel": settings.PANEL_NAME,
            "dialect": dialect,
            "db_filename": db_arc,
            "db_sha256": digest,
            "db_size": size,
            "app_version": app_version,
            "source": source_label,
            "includes": [
                "users",
                "usage",
                "groups",
                "panels",
                "panel_accounts",
                "admins",
                "settings",
                "templates",
            "api_keys",
            "analytics",
            "astra_node",
            "workers",
            ],
            "table_counts_highlight": highlight,
        }

        dest_zip.parent.mkdir(parents=True, exist_ok=True)
        if dest_zip.exists():
            dest_zip.unlink()

        # pg_dump -Fc is already compressed → ZIP_STORED (fast).
        # SQLite: light DEFLATE so large panels finish before reverse-proxy timeouts.
        db_compress = (
            zipfile.ZIP_STORED
            if dialect == "postgresql"
            else zipfile.ZIP_DEFLATED
        )
        with zipfile.ZipFile(
            dest_zip,
            "w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=1,
            allowZip64=True,
        ) as zf:
            zf.writestr(
                MANIFEST_ENTRY,
                json.dumps(manifest, ensure_ascii=False, indent=2),
                compress_type=zipfile.ZIP_DEFLATED,
            )
            zf.writestr(VERSION_ENTRY, app_version + "\n")
            zf.writestr(
                COUNTS_ENTRY,
                json.dumps(counts, ensure_ascii=False, indent=2),
                compress_type=zipfile.ZIP_DEFLATED,
            )
            zf.write(db_copy, arcname=db_arc, compress_type=db_compress)

    logger.info(
        "Backup created %s dialect=%s (%s bytes, sha256=%s…)",
        dest_zip,
        dialect,
        size,
        digest[:12],
    )
    return manifest


def _safe_extract_member(zf: zipfile.ZipFile, name: str, dest_dir: Path) -> Path:
    """Extract one member with zip-slip protection."""
    clean = name.replace("\\", "/").lstrip("/")
    if ".." in clean.split("/") or clean.startswith("/") or ":" in clean.split("/")[0]:
        raise BackupError("ساختار فایل بک‌آپ نامعتبر است")
    info = zf.getinfo(name)
    if info.is_dir():
        raise BackupError("عضو پوشه در بک‌آپ مجاز نیست")
    if info.file_size > MAX_UPLOAD_BYTES:
        raise BackupError("حجم فایل داخل بک‌آپ بیش از حد مجاز است")

    # Keep relative path under dest_dir (allow db/ prefix)
    target = (dest_dir / clean).resolve()
    if not str(target).startswith(str(dest_dir.resolve())):
        raise BackupError("مسیر استخراج نامعتبر است")
    target.parent.mkdir(parents=True, exist_ok=True)

    with zf.open(info, "r") as src, target.open("wb") as out:
        copied = 0
        while True:
            chunk = src.read(1024 * 1024)
            if not chunk:
                break
            copied += len(chunk)
            if copied > MAX_UPLOAD_BYTES:
                raise BackupError("حجم فایل داخل بک‌آپ بیش از حد مجاز است")
            out.write(chunk)
    return target


_PART_RE = re.compile(r"\.part(\d+)\.zip$", re.IGNORECASE)


def sort_backup_part_paths(paths: list[Path]) -> list[Path]:
    """Order Telegram split parts: name.part01.zip, part02, … then plain zips."""

    def key(p: Path) -> tuple[int, int, str]:
        m = _PART_RE.search(p.name)
        if m:
            return (0, int(m.group(1)), p.name.lower())
        return (1, 0, p.name.lower())

    return sorted(paths, key=key)


def join_backup_parts(part_paths: list[Path], dest: Path) -> Path:
    """Concatenate Telegram backup parts into one ZIP at dest."""
    if not part_paths:
        raise BackupError("هیچ فایلی برای چسباندن انتخاب نشده")
    ordered = sort_backup_part_paths(part_paths)
    if len(ordered) == 1:
        src = ordered[0]
        if src.resolve() != dest.resolve():
            shutil.copyfile(src, dest)
        return dest

    # Same stem family check (ignore .partNN)
    stems = []
    for p in ordered:
        m = _PART_RE.search(p.name)
        stems.append(_PART_RE.sub(".zip", p.name) if m else p.name)
    base = stems[0].lower()
    if any(s.lower() != base for s in stems):
        raise BackupError(
            "فایل‌های انتخاب‌شده از یک بک‌آپ نیستند — "
            "همهٔ بخش‌های همان نام (part01/part02/…) را با هم بفرستید"
        )

    # Detect missing part indexes when all look like parts
    idxs = []
    for p in ordered:
        m = _PART_RE.search(p.name)
        if m:
            idxs.append(int(m.group(1)))
    if idxs:
        expect = list(range(min(idxs), max(idxs) + 1))
        if sorted(idxs) != expect:
            raise BackupError(
                f"بخش‌ها ناقص‌اند — انتظار {expect[0]:02d} تا {expect[-1]:02d}، "
                f"دریافت‌شده: {', '.join(f'{i:02d}' for i in sorted(idxs))}"
            )

    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        dest.unlink()
    written = 0
    with dest.open("wb") as out:
        for p in ordered:
            with p.open("rb") as inp:
                while True:
                    chunk = inp.read(1024 * 1024)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > MAX_UPLOAD_BYTES:
                        raise BackupError(
                            "حجم فایل بک‌آپ بیش از حد مجاز است (حداکثر ۲ گیگابایت)"
                        )
                    out.write(chunk)

    if written < 64:
        raise BackupError("فایل چسبانده‌شده خالی است")
    if not zipfile.is_zipfile(dest):
        raise BackupError(
            "بعد از چسباندن بخش‌ها ZIP معتبر نشد — "
            "مطمئن شوید همهٔ partها را کامل و به ترتیب انتخاب کرده‌اید"
        )
    return dest


def validate_and_extract_backup(
    upload_path: Path, work_dir: Path
) -> tuple[Path, dict[str, Any]]:
    """Validate uploaded zip; return (db_payload_file, manifest)."""
    if not upload_path.exists() or upload_path.stat().st_size < 64:
        raise BackupError("فایل بک‌آپ خالی یا خیلی کوچک است")
    if upload_path.stat().st_size > MAX_UPLOAD_BYTES:
        raise BackupError("حجم فایل بک‌آپ بیش از حد مجاز است (حداکثر ۲ گیگابایت)")

    if not zipfile.is_zipfile(upload_path):
        raise BackupError(
            "فایل باید یک آرشیو ZIP معتبر باشد "
            "(یک فایل کامل، یا همهٔ بخش‌های .part تلگرام با هم)"
        )

    with zipfile.ZipFile(upload_path, "r") as zf:
        names = [n.replace("\\", "/") for n in zf.namelist()]
        # map original names
        name_map = {n.replace("\\", "/"): n for n in zf.namelist()}

        if MANIFEST_ENTRY not in names:
            raise BackupError("manifest.json در بک‌آپ نیست — فایل Astra نیست")

        manifest_path = _safe_extract_member(
            zf, name_map[MANIFEST_ENTRY], work_dir
        )
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise BackupError("خواندن manifest.json ناموفق بود") from exc

        if not isinstance(manifest, dict):
            raise BackupError("manifest.json نامعتبر است")

        fmt = str(manifest.get("format") or "")
        if fmt not in (BACKUP_FORMAT, BACKUP_FORMAT_V1):
            raise BackupError(
                f"فرمت بک‌آپ پشتیبانی نمی‌شود (انتظار: {BACKUP_FORMAT} یا {BACKUP_FORMAT_V1})"
            )

        dialect = str(manifest.get("dialect") or "sqlite").lower()
        if dialect not in ("sqlite", "postgresql"):
            raise BackupError(f"dialect بک‌آپ پشتیبانی نمی‌شود: {dialect}")

        # Resolve payload name
        preferred = str(manifest.get("db_filename") or "").replace("\\", "/")
        candidates: list[str] = []
        if preferred and preferred in names:
            candidates.append(preferred)
        if dialect == "sqlite":
            candidates.extend(
                [
                    DB_ENTRY_SQLITE,
                    DB_ENTRY_V1,
                    *[n for n in names if n.endswith(".db")],
                ]
            )
        else:
            candidates.extend(
                [
                    DB_ENTRY_PG,
                    "db/astra.dump",
                    "astra.dump",
                    *[n for n in names if n.endswith(".dump") or n.endswith(".backup")],
                ]
            )

        db_name = next((c for c in candidates if c in names), None)
        if not db_name:
            raise BackupError("فایل دیتابیس داخل بک‌آپ پیدا نشد")

        db_path = _safe_extract_member(zf, name_map[db_name], work_dir)

        # Canonicalize path
        if dialect == "sqlite":
            canonical = work_dir / "astra.db"
        else:
            canonical = work_dir / "astra.dump"
        if db_path.resolve() != canonical.resolve():
            if canonical.exists():
                canonical.unlink()
            canonical.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(db_path, canonical)
            db_path = canonical

    expected = manifest.get("db_sha256")
    if expected:
        actual = _sha256_file(db_path)
        if actual.lower() != str(expected).lower():
            raise BackupError("چک‌سام دیتابیس با manifest هم‌خوانی ندارد — فایل خراب است")

    if dialect == "sqlite":
        with db_path.open("rb") as f:
            head = f.read(16)
        if not head.startswith(SQLITE_HEADER):
            raise BackupError("فایل داخل بک‌آپ دیتابیس SQLite معتبر نیست")
        try:
            conn = sqlite3.connect(str(db_path))
            try:
                row = conn.execute("PRAGMA integrity_check").fetchone()
                if not row or str(row[0]).lower() != "ok":
                    raise BackupError(f"integrity_check ناموفق: {row}")
                tables = {
                    r[0]
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if "users" not in tables and "admins" not in tables:
                    raise BackupError("دیتابیس شبیه پنل Astra نیست (جداول اصلی نیست)")
            finally:
                conn.close()
        except BackupError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise BackupError(f"بررسی دیتابیس ناموفق: {exc}") from exc
    else:
        # pg_dump custom format starts with "PGDMP"
        with db_path.open("rb") as f:
            magic = f.read(5)
        if magic != b"PGDMP":
            raise BackupError("فایل dump پستگرس معتبر نیست (هدر PGDMP نیست)")

    manifest["dialect"] = dialect
    return db_path, manifest


def replace_live_database(new_db: Path) -> Path:
    """Replace live SQLite file. Caller must dispose SQLAlchemy engine first."""
    live = resolve_sqlite_path()
    live.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    safety: Path | None = None

    if live.exists():
        safety = live.with_name(f"{live.stem}.pre-restore-{stamp}{live.suffix}")
        shutil.copy2(live, safety)

    for suffix in ("-wal", "-shm"):
        side = Path(str(live) + suffix)
        if side.exists():
            try:
                side.unlink()
            except OSError as exc:
                logger.warning("Could not remove %s: %s", side, exc)

    tmp_target = live.with_name(f"{live.name}.restoring")
    if tmp_target.exists():
        tmp_target.unlink()
    shutil.copy2(new_db, tmp_target)
    tmp_target.replace(live)

    logger.info("Database restored to %s (safety=%s)", live, safety)
    return safety if safety else live


def _pg_terminate_backends(libpq: str) -> None:
    psql = _which("psql")
    if not psql:
        return
    # Terminate other sessions on this database so restore can lock
    sql = """
    SELECT pg_terminate_backend(pid)
    FROM pg_stat_activity
    WHERE datname = current_database()
      AND pid <> pg_backend_pid()
      AND backend_type = 'client backend';
    """
    try:
        subprocess.run(
            [psql, libpq, "-v", "ON_ERROR_STOP=0", "-c", sql],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except Exception:  # noqa: BLE001
        logger.debug("terminate backends failed", exc_info=True)


def restore_postgres_dump(dump_path: Path) -> str:
    """Restore pg_dump custom file into live DATABASE_URL. Returns safety note."""
    restore = _which("pg_restore")
    if not restore:
        raise BackupError(
            "ابزار pg_restore روی سرور نصب نیست — "
            "بسته postgresql-client را نصب کنید"
        )
    settings = get_settings()
    if not _is_postgres_url(settings.DATABASE_URL):
        raise BackupError(
            "بک‌آپ PostgreSQL است ولی سرور فعلی SQLite است — "
            "روی سرور مقصد DATABASE_URL را PostgreSQL بگذارید"
        )
    libpq = _pg_libpq_url(settings.DATABASE_URL)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    safety_note = f"pg-pre-restore-{stamp}"

    # Safety dump of current DB (best effort)
    try:
        safety_dir = Path(tempfile.gettempdir()) / "astra-pg-safety"
        safety_dir.mkdir(parents=True, exist_ok=True)
        safety_file = safety_dir / f"{safety_note}.dump"
        _pg_dump_to_file(safety_file, settings.DATABASE_URL)
        safety_note = str(safety_file)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not create PG safety dump: %s", exc)
        safety_note = f"{safety_note} (safety dump skipped)"

    _pg_terminate_backends(libpq)

    cmd = [
        restore,
        "--clean",
        "--if-exists",
        "--no-owner",
        "--no-acl",
        "--verbose",
        f"--dbname={libpq}",
        str(dump_path),
    ]
    # pg_restore returns 1 on some warnings; treat only >=2 as hard fail after check
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=PG_RESTORE_TIMEOUT,
            check=False,
        )
    except FileNotFoundError as exc:
        raise BackupError("pg_restore پیدا نشد") from exc
    except subprocess.TimeoutExpired as exc:
        raise BackupError("زمان بازیابی PostgreSQL تمام شد") from exc

    if proc.returncode >= 2:
        err = (proc.stderr or proc.stdout or "").strip()[-800:]
        raise BackupError(f"pg_restore ناموفق: {err or proc.returncode}")

    logger.info("PostgreSQL restored from %s (safety=%s)", dump_path, safety_note)
    return safety_note


def restore_payload(db_file: Path, manifest: dict[str, Any]) -> Path | str:
    """Restore extracted payload into the live database.

    Returns safety copy path (sqlite Path) or safety note string (postgres).
    """
    dialect = str(manifest.get("dialect") or "sqlite").lower()
    live_dialect = dialect_of()

    if dialect == "sqlite":
        if live_dialect != "sqlite":
            raise BackupError(
                "بک‌آپ SQLite است ولی سرور فعلی PostgreSQL است — "
                "dialect مبدأ و مقصد باید یکی باشد"
            )
        return replace_live_database(db_file)

    if dialect == "postgresql":
        if live_dialect != "postgresql":
            raise BackupError(
                "بک‌آپ PostgreSQL است ولی سرور فعلی SQLite است — "
                "dialect مبدأ و مقصد باید یکی باشد"
            )
        return restore_postgres_dump(db_file)

    raise BackupError(f"dialect ناشناخته: {dialect}")


def backup_status() -> dict[str, Any]:
    settings = get_settings()
    dialect = dialect_of(settings.DATABASE_URL)
    app_version = _read_app_version()
    base = {
        "format": BACKUP_FORMAT,
        "formats_accepted": [BACKUP_FORMAT, BACKUP_FORMAT_V1],
        "max_upload_bytes": MAX_UPLOAD_BYTES,
        "app_version": app_version,
        "includes": [
            "users",
            "usage",
            "groups",
            "panels",
            "admins",
            "settings",
            "templates",
            "api_keys",
            "analytics",
            "astra_node",
            "workers",
        ],
    }

    if dialect == "sqlite":
        path = resolve_sqlite_path(settings.DATABASE_URL)
        size = path.stat().st_size if path.exists() else 0
        return {
            **base,
            "supported": True,
            "dialect": "sqlite",
            "path_name": path.name,
            "size_bytes": size,
            "exists": path.exists(),
            "message": None,
            "tools_ok": True,
        }

    if dialect == "postgresql":
        dump_ok = bool(_which("pg_dump"))
        restore_ok = bool(_which("pg_restore"))
        tools_ok = dump_ok and restore_ok
        msg = None
        if not tools_ok:
            missing = []
            if not dump_ok:
                missing.append("pg_dump")
            if not restore_ok:
                missing.append("pg_restore")
            msg = (
                "برای بک‌آپ/بازیابی PostgreSQL این ابزارها لازم است: "
                + ", ".join(missing)
                + " (بسته postgresql-client)"
            )
        return {
            **base,
            "supported": tools_ok,
            "dialect": "postgresql",
            "path_name": _pg_safe_label(settings.DATABASE_URL),
            "size_bytes": None,
            "exists": True,
            "message": msg,
            "tools_ok": tools_ok,
            "pg_dump": dump_ok,
            "pg_restore": restore_ok,
        }

    return {
        **base,
        "supported": False,
        "dialect": dialect,
        "message": f"بک‌آپ برای این نوع دیتابیس فعال نیست ({dialect})",
        "tools_ok": False,
    }


def suggested_backup_filename() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    panel = re.sub(r"[^\w\-]+", "-", get_settings().PANEL_NAME.strip()) or "Astra"
    dialect = dialect_of()
    tag = "pg" if dialect == "postgresql" else "sqlite"
    return f"{panel}-backup-{tag}-{stamp}.zip"


# ── Ready-cache so download is instant after a short prepare (avoids CF timeout)
_BACKUP_CACHE_DIR = Path(
    os.environ.get("ASTRA_BACKUP_CACHE_DIR", "/opt/astra/data/backups")
)
_BACKUP_CACHE_ZIP = _BACKUP_CACHE_DIR / "latest.zip"
_BACKUP_CACHE_META = _BACKUP_CACHE_DIR / "latest.json"
_BACKUP_CACHE_TTL_SEC = 20 * 60  # serve for 20 minutes
_backup_prepare_lock = None  # threading via file flag; asyncio lock set by API


def backup_cache_dir() -> Path:
    _BACKUP_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    return _BACKUP_CACHE_DIR


def backup_cache_meta() -> dict[str, Any]:
    """Status of the last prepared zip (for UI polling)."""
    meta: dict[str, Any] = {
        "ready": False,
        "building": False,
        "bytes": 0,
        "age_sec": None,
        "filename": None,
        "error": None,
        "created_at": None,
    }
    flag = backup_cache_dir() / "building.flag"
    meta["building"] = flag.is_file()
    if not _BACKUP_CACHE_ZIP.is_file():
        if _BACKUP_CACHE_META.is_file():
            try:
                raw = json.loads(_BACKUP_CACHE_META.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and raw.get("error"):
                    meta["error"] = str(raw.get("error"))
            except Exception:  # noqa: BLE001
                pass
        return meta
    try:
        size = int(_BACKUP_CACHE_ZIP.stat().st_size)
        mtime = _BACKUP_CACHE_ZIP.stat().st_mtime
        age = max(0.0, time.time() - mtime)
        info: dict[str, Any] = {}
        if _BACKUP_CACHE_META.is_file():
            try:
                loaded = json.loads(_BACKUP_CACHE_META.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    info = loaded
            except Exception:  # noqa: BLE001
                info = {}
        fresh = age <= float(_BACKUP_CACHE_TTL_SEC) and size > 64
        meta.update(
            {
                "ready": fresh,
                "bytes": size,
                "age_sec": int(age),
                "filename": info.get("filename") or suggested_backup_filename(),
                "created_at": info.get("created_at"),
                "error": None if fresh else info.get("error"),
                "manifest": info.get("manifest") if fresh else None,
            }
        )
        return meta
    except Exception as exc:  # noqa: BLE001
        meta["error"] = str(exc)
        return meta


def get_fresh_backup_zip() -> tuple[Path, str, int] | None:
    """Return (path, filename, bytes) if cache is fresh; else None."""
    meta = backup_cache_meta()
    if not meta.get("ready"):
        return None
    path = _BACKUP_CACHE_ZIP
    if not path.is_file():
        return None
    name = str(meta.get("filename") or suggested_backup_filename())
    return path, name, int(meta.get("bytes") or path.stat().st_size)


def build_backup_zip_cached() -> dict[str, Any]:
    """Build zip into the durable cache path (safe for bg prepare + download)."""
    cache_dir = backup_cache_dir()
    flag = cache_dir / "building.flag"
    tmp_zip = cache_dir / f"building-{os.getpid()}.zip"
    flag.write_text(str(time.time()), encoding="utf-8")
    try:
        if tmp_zip.exists():
            tmp_zip.unlink()
        manifest = build_backup_zip(tmp_zip)
        filename = suggested_backup_filename()
        # Atomic replace
        os.replace(tmp_zip, _BACKUP_CACHE_ZIP)
        meta = {
            "filename": filename,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "bytes": _BACKUP_CACHE_ZIP.stat().st_size,
            "manifest": {
                "format": manifest.get("format"),
                "dialect": manifest.get("dialect"),
                "db_size": manifest.get("db_size"),
                "app_version": manifest.get("app_version"),
                "table_counts_highlight": manifest.get("table_counts_highlight"),
            },
        }
        _BACKUP_CACHE_META.write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return meta
    except Exception as exc:
        try:
            _BACKUP_CACHE_META.write_text(
                json.dumps(
                    {"error": str(exc), "created_at": datetime.now(timezone.utc).isoformat()},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
        except Exception:  # noqa: BLE001
            pass
        raise
    finally:
        try:
            flag.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
        try:
            if tmp_zip.exists():
                tmp_zip.unlink()
        except Exception:  # noqa: BLE001
            pass
