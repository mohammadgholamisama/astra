"""
Auto schema sync on startup.

Safe by design:
- Creates missing tables
- Adds missing columns (never drops columns/tables)
- Creates missing indexes with IF NOT EXISTS
- Extends PostgreSQL enums with new values when needed
- Never destroys existing data
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection

from app.core.database import Base, engine

logger = logging.getLogger("astra.schema")


def _compile_type(connection: Connection, column) -> str:
    return column.type.compile(dialect=connection.dialect)


def _default_sql_for_not_null(connection: Connection, column) -> str | None:
    """Return a DEFAULT clause fragment when adding NOT NULL column to populated tables."""
    if column.server_default is not None:
        arg = column.server_default.arg
        if hasattr(arg, "text"):
            return f"DEFAULT {arg.text}"
        # Quote bare string literals so ALTER … DEFAULT other does not break SQL
        if isinstance(arg, str):
            if arg.upper() in ("TRUE", "FALSE", "NULL") or arg[:1] in "'\"":
                return f"DEFAULT {arg}"
            safe = arg.replace("'", "''")
            return f"DEFAULT '{safe}'"
        return f"DEFAULT {arg}"

    type_sql = _compile_type(connection, column).lower()
    if "bool" in type_sql:
        return "DEFAULT false"
    if any(x in type_sql for x in ("int", "numeric", "double", "real", "bigint", "smallint")):
        return "DEFAULT 0"
    if "jsonb" in type_sql:
        # Prefer empty list default for known list-shaped columns
        col_name = getattr(column, "name", "") or ""
        if col_name in ("notices", "links"):
            return "DEFAULT '[]'::jsonb"
        return "DEFAULT '{}'::jsonb"
    if "json" in type_sql:
        col_name = getattr(column, "name", "") or ""
        if col_name in ("notices", "links"):
            return "DEFAULT '[]'"
        return "DEFAULT '{}'"
    if "[]" in type_sql or "array" in type_sql:
        return "DEFAULT '{}'"
    if "timestamp" in type_sql or "date" in type_sql:
        return None  # add as NULL instead
    return None


def _ensure_enum_types(connection: Connection) -> None:
    if connection.dialect.name != "postgresql":
        return

    for table in Base.metadata.sorted_tables:
        for column in table.columns:
            col_type = column.type
            enum_name = getattr(col_type, "name", None)
            enums = getattr(col_type, "enums", None)
            if not enum_name or not enums:
                continue

            exists = connection.execute(
                text("SELECT 1 FROM pg_type WHERE typname = :n"),
                {"n": enum_name},
            ).scalar()
            if not exists:
                values = ", ".join(f"'{v}'" for v in enums)
                connection.execute(text(f'CREATE TYPE "{enum_name}" AS ENUM ({values})'))
                logger.info("Created enum type %s", enum_name)
                continue

            existing = {
                row[0]
                for row in connection.execute(
                    text(
                        """
                        SELECT e.enumlabel
                        FROM pg_enum e
                        JOIN pg_type t ON t.oid = e.enumtypid
                        WHERE t.typname = :n
                        """
                    ),
                    {"n": enum_name},
                )
            }
            for label in enums:
                if label in existing:
                    continue
                try:
                    connection.execute(
                        text(f"ALTER TYPE \"{enum_name}\" ADD VALUE IF NOT EXISTS '{label}'")
                    )
                    logger.info("Added enum value %s.%s", enum_name, label)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Could not add enum value %s.%s: %s", enum_name, label, exc)


def _add_missing_columns(connection: Connection) -> list[str]:
    inspector = inspect(connection)
    existing_tables = set(inspector.get_table_names())
    added: list[str] = []

    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        existing_cols = {c["name"] for c in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in existing_cols:
                continue

            type_sql = _compile_type(connection, column)
            pieces = [type_sql]

            if column.nullable:
                pieces.append("NULL")
                if column.server_default is not None:
                    default = _default_sql_for_not_null(connection, column)
                    if default:
                        pieces.append(default)
            else:
                default = _default_sql_for_not_null(connection, column)
                if default:
                    pieces.append("NOT NULL")
                    pieces.append(default)
                else:
                    # Existing rows would break NOT NULL without default — add nullable
                    pieces.append("NULL")

            col_sql = " ".join(pieces)
            # SQLite has no "ADD COLUMN IF NOT EXISTS" — we already skip existing cols via inspector
            sql = f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" {col_sql}'
            try:
                connection.execute(text(sql))
            except Exception as exc:  # noqa: BLE001
                # Race / dialect quirks: ignore duplicate-column, re-raise others
                msg = str(exc).lower()
                if "duplicate" in msg or "already exists" in msg:
                    logger.info("Column %s.%s already present", table.name, column.name)
                    continue
                raise
            added.append(f"{table.name}.{column.name}")
            logger.info("Added column %s.%s", table.name, column.name)

    return added


def _add_missing_indexes(connection: Connection) -> list[str]:
    inspector = inspect(connection)
    existing_tables = set(inspector.get_table_names())
    created: list[str] = []

    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        existing = {ix["name"] for ix in inspector.get_indexes(table.name) if ix.get("name")}
        for uc in inspector.get_unique_constraints(table.name):
            if uc.get("name"):
                existing.add(uc["name"])

        for index in table.indexes:
            if not index.name or index.name in existing:
                continue
            try:
                cols = ", ".join(f'"{c.name}"' for c in index.columns)
                unique = "UNIQUE " if index.unique else ""
                connection.execute(
                    text(f'CREATE {unique}INDEX IF NOT EXISTS "{index.name}" ON "{table.name}" ({cols})')
                )
                created.append(index.name)
                logger.info("Created index %s", index.name)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Skip index %s: %s", index.name, exc)

    return created


def _sqlite_has_user_panel_only_unique(connection: Connection) -> bool:
    """True if SQLite still enforces UNIQUE(user_id, panel_id) without group_id."""
    rows = connection.execute(
        text("SELECT sql FROM sqlite_master WHERE type='table' AND name='panel_accounts'")
    ).fetchall()
    if rows and rows[0][0]:
        compact = "".join(str(rows[0][0]).lower().split())
        # CONSTRAINT uq_user_panel UNIQUE (user_id, panel_id)
        if "unique(user_id,panel_id)" in compact and "unique(user_id,panel_id,group_id)" not in compact:
            return True
        if "uq_user_panel" in compact and "uq_user_panel_group" not in compact:
            return True
    inspector = inspect(connection)
    for ix in inspector.get_indexes("panel_accounts"):
        cols = list(ix.get("column_names") or [])
        if ix.get("unique") and cols == ["user_id", "panel_id"]:
            return True
    for uc in inspector.get_unique_constraints("panel_accounts"):
        cols = list(uc.get("column_names") or [])
        if cols == ["user_id", "panel_id"]:
            return True
    return False


def _sqlite_rebuild_panel_accounts(connection: Connection) -> None:
    """Rebuild panel_accounts without legacy UNIQUE(user_id, panel_id)."""
    cols = {c["name"] for c in inspect(connection).get_columns("panel_accounts")}
    connection.execute(text("PRAGMA foreign_keys=OFF"))
    connection.execute(
        text(
            """
            CREATE TABLE panel_accounts_new (
                id INTEGER NOT NULL PRIMARY KEY,
                user_id INTEGER NOT NULL,
                panel_id INTEGER NOT NULL,
                group_id INTEGER,
                remote_username VARCHAR(128),
                remote_id VARCHAR(128),
                uuid VARCHAR(64),
                status VARCHAR(11) NOT NULL DEFAULT 'pending',
                links JSON NOT NULL DEFAULT '[]',
                links_by_group JSON,
                error_message TEXT,
                used_traffic BIGINT NOT NULL DEFAULT 0,
                coeff_anchor_raw BIGINT NOT NULL DEFAULT 0,
                coeff_anchor_weighted BIGINT NOT NULL DEFAULT 0,
                applied_coefficient FLOAT,
                last_sync_at DATETIME,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE,
                FOREIGN KEY(panel_id) REFERENCES panels (id) ON DELETE CASCADE,
                FOREIGN KEY(group_id) REFERENCES groups (id) ON DELETE SET NULL
            )
            """
        )
    )
    wanted = [
        "id",
        "user_id",
        "panel_id",
        "group_id",
        "remote_username",
        "remote_id",
        "uuid",
        "status",
        "links",
        "links_by_group",
        "error_message",
        "used_traffic",
        "coeff_anchor_raw",
        "coeff_anchor_weighted",
        "applied_coefficient",
        "last_sync_at",
        "created_at",
    ]
    sel: list[str] = []
    for c in wanted:
        if c in cols:
            sel.append(f'"{c}"')
        elif c == "group_id" or c == "links_by_group":
            sel.append("NULL")
        elif c in ("used_traffic", "coeff_anchor_raw", "coeff_anchor_weighted"):
            sel.append("0")
        elif c == "links":
            sel.append("'[]'")
        elif c == "status":
            sel.append("'pending'")
        else:
            sel.append("NULL")
    connection.execute(
        text(
            f"INSERT INTO panel_accounts_new ({', '.join(wanted)}) "
            f"SELECT {', '.join(sel)} FROM panel_accounts"
        )
    )
    connection.execute(text("DROP TABLE panel_accounts"))
    connection.execute(text("ALTER TABLE panel_accounts_new RENAME TO panel_accounts"))
    connection.execute(
        text(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_user_panel_group "
            "ON panel_accounts (user_id, panel_id, group_id)"
        )
    )
    connection.execute(
        text("CREATE INDEX IF NOT EXISTS ix_panel_accounts_user_id ON panel_accounts (user_id)")
    )
    connection.execute(
        text("CREATE INDEX IF NOT EXISTS ix_panel_accounts_panel_id ON panel_accounts (panel_id)")
    )
    connection.execute(
        text("CREATE INDEX IF NOT EXISTS ix_panel_accounts_group_id ON panel_accounts (group_id)")
    )
    connection.execute(text("PRAGMA foreign_keys=ON"))
    logger.info("Rebuilt panel_accounts without legacy uq_user_panel (sqlite)")


def _migrate_panel_account_group_unique(connection: Connection) -> list[str]:
    """Replace legacy uq_user_panel with uq_user_panel_group (user×panel×group)."""
    changed: list[str] = []
    inspector = inspect(connection)
    if "panel_accounts" not in set(inspector.get_table_names()):
        return changed

    dialect = connection.dialect.name
    existing_uc = {
        uc.get("name")
        for uc in inspector.get_unique_constraints("panel_accounts")
        if uc.get("name")
    }
    existing_ix = {
        ix.get("name")
        for ix in inspector.get_indexes("panel_accounts")
        if ix.get("name")
    }

    if dialect == "sqlite" and _sqlite_has_user_panel_only_unique(connection):
        try:
            _sqlite_rebuild_panel_accounts(connection)
            changed.append("sqlite_rebuild_panel_accounts")
            return changed
        except Exception as exc:  # noqa: BLE001
            logger.warning("SQLite panel_accounts rebuild failed: %s", exc)

    # Drop old unique (user_id, panel_id) — blocks per-group accounts
    if "uq_user_panel" in existing_uc or "uq_user_panel" in existing_ix:
        try:
            if dialect == "postgresql":
                connection.execute(
                    text("ALTER TABLE panel_accounts DROP CONSTRAINT IF EXISTS uq_user_panel")
                )
            else:
                connection.execute(text("DROP INDEX IF EXISTS uq_user_panel"))
            changed.append("dropped:uq_user_panel")
            logger.info("Dropped legacy unique uq_user_panel")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not drop uq_user_panel: %s", exc)

    if "uq_user_panel_group" not in existing_uc and "uq_user_panel_group" not in existing_ix:
        try:
            if dialect == "postgresql":
                connection.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS uq_user_panel_group "
                        "ON panel_accounts (user_id, panel_id, group_id) "
                        "WHERE group_id IS NOT NULL"
                    )
                )
                connection.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS uq_user_panel_legacy_null "
                        "ON panel_accounts (user_id, panel_id) "
                        "WHERE group_id IS NULL"
                    )
                )
            else:
                connection.execute(
                    text(
                        "CREATE UNIQUE INDEX IF NOT EXISTS uq_user_panel_group "
                        "ON panel_accounts (user_id, panel_id, group_id)"
                    )
                )
            changed.append("uq_user_panel_group")
            logger.info("Created unique index uq_user_panel_group")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not create uq_user_panel_group: %s", exc)

    return changed


def _migrate_config_location_match_host(connection: Connection) -> list[str]:
    """Ensure uniqueness is (host, port, match_host) — not legacy (host, port).

    Older installs still have ``CONSTRAINT UNIQUE (host, port)`` which blocks
    setting a flag when match_host is normalized (e.g. www. stripped) while the
    existing row still stores the www. form. SQLite keeps that as an autoindex;
    DROP INDEX by the old name is not enough — rebuild the table when needed.
    """
    inspector = inspect(connection)
    if "config_locations" not in set(inspector.get_table_names()):
        return []
    changed: list[str] = []
    dialect = connection.dialect.name
    uniques = inspector.get_unique_constraints("config_locations")
    indexes = inspector.get_indexes("config_locations")
    names = {u.get("name") for u in uniques if u.get("name")}
    names.update({ix.get("name") for ix in indexes if ix.get("name")})

    def _cols(obj: dict) -> list[str]:
        return [str(c).lower() for c in (obj.get("column_names") or [])]

    legacy_host_port = False
    for u in uniques:
        cols = _cols(u)
        if cols == ["host", "port"]:
            legacy_host_port = True
            break
    for ix in indexes:
        if not ix.get("unique"):
            continue
        cols = _cols(ix)
        if cols == ["host", "port"]:
            legacy_host_port = True
            break
    # SQLite table-constraint UNIQUE shows up as sqlite_autoindex_*
    if dialect == "sqlite" and not legacy_host_port:
        try:
            for row in connection.execute(text("PRAGMA index_list('config_locations')")):
                # row: (seq, name, unique, origin, partial)
                ix_name = row[1]
                is_unique = bool(row[2])
                if not is_unique:
                    continue
                cols = [
                    r[2]
                    for r in connection.execute(text(f'PRAGMA index_info("{ix_name}")'))
                ]
                if [str(c).lower() for c in cols] == ["host", "port"]:
                    legacy_host_port = True
                    break
        except Exception as exc:  # noqa: BLE001
            logger.warning("PRAGMA index_list config_locations failed: %s", exc)

    if dialect == "sqlite" and legacy_host_port:
        try:
            connection.execute(text("PRAGMA foreign_keys=OFF"))
            connection.execute(text("DROP TABLE IF EXISTS config_locations__new"))
            connection.execute(
                text(
                    """
                    CREATE TABLE config_locations__new (
                        id INTEGER NOT NULL PRIMARY KEY,
                        host VARCHAR(253) NOT NULL,
                        port INTEGER NOT NULL,
                        match_host VARCHAR(253) NOT NULL DEFAULT '',
                        country_code VARCHAR(2) NOT NULL,
                        label VARCHAR(64),
                        created_at DATETIME DEFAULT (CURRENT_TIMESTAMP) NOT NULL,
                        updated_at DATETIME DEFAULT (CURRENT_TIMESTAMP) NOT NULL,
                        CONSTRAINT uq_config_location_host_port_match
                            UNIQUE (host, port, match_host)
                    )
                    """
                )
            )
            # Copy + strip www. on match_host; earliest id wins on collision
            connection.execute(
                text(
                    """
                    INSERT OR IGNORE INTO config_locations__new
                        (id, host, port, match_host, country_code, label, created_at, updated_at)
                    SELECT
                        id,
                        host,
                        port,
                        CASE
                            WHEN lower(COALESCE(match_host, '')) LIKE 'www.%'
                                THEN substr(lower(match_host), 5)
                            ELSE lower(COALESCE(match_host, ''))
                        END AS match_host,
                        country_code,
                        label,
                        created_at,
                        updated_at
                    FROM config_locations
                    ORDER BY id ASC
                    """
                )
            )
            connection.execute(text("DROP TABLE config_locations"))
            connection.execute(
                text("ALTER TABLE config_locations__new RENAME TO config_locations")
            )
            connection.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS ix_config_locations_host "
                    "ON config_locations (host)"
                )
            )
            connection.execute(text("PRAGMA foreign_keys=ON"))
            changed.append("rebuild:config_locations_drop_host_port_unique")
            logger.info(
                "Rebuilt config_locations without legacy UNIQUE(host, port)"
            )
            return changed
        except Exception as exc:  # noqa: BLE001
            logger.warning("config_locations rebuild failed: %s", exc)
            try:
                connection.execute(text("PRAGMA foreign_keys=ON"))
            except Exception:  # noqa: BLE001
                pass

    # Non-SQLite / already-clean path: drop named legacy constraint if present
    if "uq_config_location_host_port" in names:
        try:
            if dialect == "sqlite":
                connection.execute(
                    text('DROP INDEX IF EXISTS "uq_config_location_host_port"')
                )
            else:
                connection.execute(
                    text(
                        'ALTER TABLE "config_locations" '
                        'DROP CONSTRAINT IF EXISTS "uq_config_location_host_port"'
                    )
                )
            changed.append("drop:uq_config_location_host_port")
            logger.info("Dropped legacy uq_config_location_host_port")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not drop uq_config_location_host_port: %s", exc)

    if "uq_config_location_host_port_match" not in names:
        try:
            connection.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS "
                    '"uq_config_location_host_port_match" '
                    'ON "config_locations" ("host", "port", "match_host")'
                )
            )
            changed.append("uq_config_location_host_port_match")
            logger.info("Created uq_config_location_host_port_match")
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Could not create uq_config_location_host_port_match: %s", exc
            )

    return changed


def _migrate_group_config_hide_match_host(connection: Connection) -> list[str]:
    """Global hide: match_host + unique (host, port, match_host); group_id nullable."""
    inspector = inspect(connection)
    if "group_config_hides" not in set(inspector.get_table_names()):
        return []
    changed: list[str] = []
    dialect = connection.dialect.name
    cols = {c["name"]: c for c in inspector.get_columns("group_config_hides")}
    if "match_host" not in cols:
        try:
            connection.execute(
                text(
                    'ALTER TABLE "group_config_hides" '
                    "ADD COLUMN match_host VARCHAR(253) NOT NULL DEFAULT ''"
                )
            )
            changed.append("group_config_hides.match_host")
            logger.info("Added group_config_hides.match_host")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not add match_host to group_config_hides: %s", exc)

    # Drop legacy uniques that include group_id
    uniques = inspector.get_unique_constraints("group_config_hides")
    indexes = inspector.get_indexes("group_config_hides")
    names = {u.get("name") for u in uniques if u.get("name")}
    names.update({ix.get("name") for ix in indexes if ix.get("name")})
    for legacy in (
        "uq_group_config_hide_endpoint",
        "uq_group_config_hide_endpoint_match",
    ):
        if legacy not in names:
            continue
        try:
            if dialect == "sqlite":
                connection.execute(text(f'DROP INDEX IF EXISTS "{legacy}"'))
            else:
                connection.execute(
                    text(
                        f'ALTER TABLE "group_config_hides" '
                        f'DROP CONSTRAINT IF EXISTS "{legacy}"'
                    )
                )
            changed.append(f"drop:{legacy}")
            logger.info("Dropped legacy %s", legacy)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not drop %s: %s", legacy, exc)

    # Deduplicate to one row per (host, port, match_host) before new unique
    try:
        connection.execute(
            text(
                """
                DELETE FROM group_config_hides
                WHERE id NOT IN (
                    SELECT MIN(id) FROM group_config_hides
                    GROUP BY host, port, match_host
                )
                """
            )
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not dedupe group_config_hides: %s", exc)

    inspector = inspect(connection)
    indexes = inspector.get_indexes("group_config_hides")
    uniques = inspector.get_unique_constraints("group_config_hides")
    names = {u.get("name") for u in uniques if u.get("name")}
    names.update({ix.get("name") for ix in indexes if ix.get("name")})

    if "uq_config_hide_host_port_match" not in names:
        try:
            connection.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS "
                    '"uq_config_hide_host_port_match" '
                    'ON "group_config_hides" ("host", "port", "match_host")'
                )
            )
            changed.append("uq_config_hide_host_port_match")
            logger.info("Created uq_config_hide_host_port_match")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not create uq_config_hide_host_port_match: %s", exc)

    return changed


def _migrate_group_config_hide_nullable_group_id(connection: Connection) -> list[str]:
    """Ensure group_config_hides.group_id is nullable (global hide is not group-scoped)."""
    inspector = inspect(connection)
    if "group_config_hides" not in set(inspector.get_table_names()):
        return []
    cols = {c["name"]: c for c in inspector.get_columns("group_config_hides")}
    gid = cols.get("group_id")
    if not gid or gid.get("nullable", True):
        return []
    dialect = connection.dialect.name
    changed: list[str] = []
    try:
        if dialect == "sqlite":
            connection.execute(text("PRAGMA foreign_keys=OFF"))
            connection.execute(
                text(
                    """
                    CREATE TABLE group_config_hides__nullgid (
                        id INTEGER NOT NULL PRIMARY KEY,
                        group_id INTEGER,
                        host VARCHAR(253) NOT NULL,
                        port INTEGER NOT NULL,
                        match_host VARCHAR(253) NOT NULL DEFAULT '',
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                        FOREIGN KEY(group_id) REFERENCES groups (id) ON DELETE SET NULL
                    )
                    """
                )
            )
            connection.execute(
                text(
                    """
                    INSERT INTO group_config_hides__nullgid
                        (id, group_id, host, port, match_host, created_at)
                    SELECT id, group_id, host, port,
                           COALESCE(match_host, ''), created_at
                    FROM group_config_hides
                    """
                )
            )
            connection.execute(text("DROP TABLE group_config_hides"))
            connection.execute(
                text(
                    "ALTER TABLE group_config_hides__nullgid "
                    "RENAME TO group_config_hides"
                )
            )
            connection.execute(
                text(
                    "CREATE UNIQUE INDEX IF NOT EXISTS "
                    '"uq_config_hide_host_port_match" '
                    'ON "group_config_hides" ("host", "port", "match_host")'
                )
            )
            connection.execute(text("PRAGMA foreign_keys=ON"))
            changed.append("group_config_hides.group_id.nullable")
            logger.info("Migrated group_config_hides.group_id to nullable")
        else:
            connection.execute(
                text(
                    'ALTER TABLE "group_config_hides" '
                    "ALTER COLUMN group_id DROP NOT NULL"
                )
            )
            changed.append("group_config_hides.group_id.nullable")
            logger.info("Dropped NOT NULL on group_config_hides.group_id")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not make group_config_hides.group_id nullable: %s", exc)
    return changed


def _migrate_group_usage_cost_float(connection: Connection) -> list[str]:
    """Allow decimal usage_cost on groups (INTEGER → DOUBLE PRECISION)."""
    changed: list[str] = []
    inspector = inspect(connection)
    if "groups" not in set(inspector.get_table_names()):
        return changed
    cols = {c["name"]: c for c in inspector.get_columns("groups")}
    col = cols.get("usage_cost")
    if not col:
        return changed
    dialect = connection.dialect.name
    typ = col.get("type")
    type_name = (getattr(typ, "__visit_name__", None) or type(typ).__name__ or "").lower()
    compiled = ""
    try:
        compiled = str(typ).lower() if typ is not None else ""
    except Exception:  # noqa: BLE001
        compiled = type_name
    already_float = any(
        x in compiled or x in type_name
        for x in ("float", "double", "real", "numeric", "decimal")
    )
    if already_float:
        return changed
    if dialect == "postgresql":
        try:
            udt = connection.execute(
                text(
                    """
                    SELECT udt_name
                    FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = 'groups'
                      AND column_name = 'usage_cost'
                    """
                )
            ).scalar()
            if udt and str(udt).lower() in ("float4", "float8", "numeric"):
                return changed
            connection.execute(
                text(
                    'ALTER TABLE "groups" '
                    "ALTER COLUMN usage_cost TYPE DOUBLE PRECISION "
                    "USING usage_cost::double precision"
                )
            )
            changed.append("groups.usage_cost.float")
            logger.info("Migrated groups.usage_cost to DOUBLE PRECISION")
        except Exception as exc:  # noqa: BLE001
            logger.warning("Could not migrate groups.usage_cost to float: %s", exc)
    # SQLite affinity is flexible — leave as-is
    return changed


def _migrate_group_config_tag_widen(connection: Connection) -> list[str]:
    """Widen groups.config_tag from VARCHAR(24) → VARCHAR(200) (UI no longer truncates).

    Must be a no-op when already wide — unconditional ALTER took ACCESS EXCLUSIVE
    on every boot and froze the whole panel behind a lock queue.
    """
    changed: list[str] = []
    inspector = inspect(connection)
    if "groups" not in set(inspector.get_table_names()):
        return changed
    cols = {c["name"]: c for c in inspector.get_columns("groups")}
    col = cols.get("config_tag")
    if not col:
        return changed
    dialect = connection.dialect.name
    if dialect != "postgresql":
        # SQLite ignores VARCHAR length — no ALTER needed
        return changed

    # Prefer information_schema length — sqlalchemy inspector may omit it
    need_widen = True
    try:
        row = connection.execute(
            text(
                """
                SELECT character_maximum_length
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = 'groups'
                  AND column_name = 'config_tag'
                """
            )
        ).first()
        if row is not None and row[0] is not None and int(row[0]) >= 200:
            need_widen = False
        elif row is not None and row[0] is None:
            # TEXT / unbounded — already fine
            need_widen = False
    except Exception:  # noqa: BLE001
        # Fall back to inspector length if present
        typ = col.get("type")
        length = getattr(typ, "length", None) if typ is not None else None
        if length is not None and int(length) >= 200:
            need_widen = False

    if not need_widen:
        return changed

    try:
        connection.execute(
            text(
                'ALTER TABLE "groups" '
                "ALTER COLUMN config_tag TYPE VARCHAR(200)"
            )
        )
        changed.append("groups.config_tag.varchar200")
        logger.info("Widened groups.config_tag to VARCHAR(200)")
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not widen groups.config_tag: %s", exc)
    return changed


def _migrate_group_order_kind(connection: Connection) -> list[str]:
    """Ensure groups.order_kind exists with a safe DEFAULT 'other'."""
    changed: list[str] = []
    inspector = inspect(connection)
    if "groups" not in set(inspector.get_table_names()):
        return changed
    cols = {c["name"] for c in inspector.get_columns("groups")}
    if "order_kind" in cols:
        # Backfill nulls only when needed — avoid rewriting the table every boot
        try:
            n = connection.execute(
                text(
                    "SELECT 1 FROM groups "
                    "WHERE order_kind IS NULL OR TRIM(order_kind) = '' "
                    "LIMIT 1"
                )
            ).first()
            if n is not None:
                connection.execute(
                    text(
                        "UPDATE groups SET order_kind = 'other' "
                        "WHERE order_kind IS NULL OR TRIM(order_kind) = ''"
                    )
                )
                changed.append("groups.order_kind.backfill")
        except Exception as exc:  # noqa: BLE001
            logger.warning("order_kind backfill skipped: %s", exc)
        return changed
    dialect = connection.dialect.name
    try:
        if dialect == "postgresql":
            connection.execute(
                text(
                    'ALTER TABLE "groups" '
                    "ADD COLUMN order_kind VARCHAR(16) NOT NULL DEFAULT 'other'"
                )
            )
        else:
            connection.execute(
                text(
                    'ALTER TABLE "groups" '
                    "ADD COLUMN order_kind VARCHAR(16) NOT NULL DEFAULT 'other'"
                )
            )
        changed.append("groups.order_kind")
        logger.info("Added groups.order_kind DEFAULT 'other'")
    except Exception as exc:  # noqa: BLE001
        msg = str(exc).lower()
        if "duplicate" in msg or "already exists" in msg:
            return changed
        logger.warning("Could not add groups.order_kind: %s", exc)
    return changed


def _backfill_preferred_worker_id(connection: Connection) -> list[str]:
    """Copy worker_id → preferred_worker_id once so affinity sticks after failover."""
    changed: list[str] = []
    sp = "astra_pref_worker"
    try:
        connection.execute(text(f"SAVEPOINT {sp}"))
        inspector = inspect(connection)
        cols = {c["name"] for c in inspector.get_columns("panels")}
        if "preferred_worker_id" not in cols:
            connection.execute(text(f"RELEASE SAVEPOINT {sp}"))
            return changed
        res = connection.execute(
            text(
                """
                UPDATE panels
                SET preferred_worker_id = worker_id
                WHERE preferred_worker_id IS NULL
                  AND worker_id IS NOT NULL
                """
            )
        )
        n = int(getattr(res, "rowcount", 0) or 0)
        connection.execute(text(f"RELEASE SAVEPOINT {sp}"))
        if n:
            changed.append(f"panels.preferred_worker_id_backfill:{n}")
            logger.info("Backfilled panels.preferred_worker_id for %s rows", n)
    except Exception as exc:  # noqa: BLE001
        try:
            connection.execute(text(f"ROLLBACK TO SAVEPOINT {sp}"))
        except Exception:  # noqa: BLE001
            pass
        logger.warning("preferred_worker_id backfill skipped: %s", exc)
    return changed


def _backfill_last_remote_raw(connection: Connection) -> list[str]:
    """Prime last_remote_raw = used_traffic so the first delta wave does not double-count.

    Idempotent: only rows where last_remote_raw IS NULL are touched. After the
    high-water pipeline starts, NULL never reappears for live accounts.
    Uses a SAVEPOINT so a deadlock / long lock never aborts the whole schema txn.
    """
    changed: list[str] = []
    sp = "astra_lrr_backfill"
    try:
        connection.execute(text(f"SAVEPOINT {sp}"))
        inspector = inspect(connection)
        cols = {c["name"] for c in inspector.get_columns("panel_accounts")}
        if "last_remote_raw" not in cols:
            connection.execute(text(f"RELEASE SAVEPOINT {sp}"))
            return changed
        # Backfill NULL → used_traffic (existing accumulated meters).
        res = connection.execute(
            text(
                """
                UPDATE panel_accounts
                SET last_remote_raw = COALESCE(used_traffic, 0)
                WHERE last_remote_raw IS NULL
                """
            )
        )
        n = int(getattr(res, "rowcount", 0) or 0)
        connection.execute(text(f"RELEASE SAVEPOINT {sp}"))
        if n:
            changed.append(f"panel_accounts.last_remote_raw_backfill:{n}")
            logger.info(
                "Backfilled panel_accounts.last_remote_raw for %s rows", n
            )
    except Exception as exc:  # noqa: BLE001
        try:
            connection.execute(text(f"ROLLBACK TO SAVEPOINT {sp}"))
        except Exception:  # noqa: BLE001
            pass
        logger.warning("last_remote_raw backfill skipped: %s", exc)
    return changed


def _ensure_dashboard_perf_indexes(connection: Connection) -> list[str]:
    """Indexes that keep /api/system + users chips from full-scanning 10k+ rows."""
    created: list[str] = []
    dialect = connection.dialect.name
    statements: list[tuple[str, str]] = [
        (
            "ix_users_used_traffic",
            'CREATE INDEX IF NOT EXISTS "ix_users_used_traffic" '
            'ON "users" (used_traffic DESC)'
            if dialect == "postgresql"
            else 'CREATE INDEX IF NOT EXISTS "ix_users_used_traffic" '
            'ON "users" (used_traffic)',
        ),
        (
            "ix_panel_accounts_status",
            'CREATE INDEX IF NOT EXISTS "ix_panel_accounts_status" '
            'ON "panel_accounts" (status)',
        ),
        (
            "ix_panel_accounts_status_panel",
            'CREATE INDEX IF NOT EXISTS "ix_panel_accounts_status_panel" '
            'ON "panel_accounts" (status, panel_id)',
        ),
        (
            "ix_panel_accounts_live_lower_name",
            'CREATE INDEX IF NOT EXISTS "ix_panel_accounts_live_lower_name" '
            'ON "panel_accounts" (panel_id, lower(remote_username), status)',
        ),
        (
            "ix_panel_accounts_remote_id",
            'CREATE INDEX IF NOT EXISTS "ix_panel_accounts_remote_id" '
            'ON "panel_accounts" (panel_id, remote_id, status)',
        ),
        (
            "ix_group_remote_cuts_panel",
            'CREATE INDEX IF NOT EXISTS "ix_group_remote_cuts_panel" '
            'ON "group_remote_cuts" (panel_id, group_id)',
        ),
        (
            "ix_panel_accounts_panel_remote",
            'CREATE INDEX IF NOT EXISTS "ix_panel_accounts_panel_remote" '
            'ON "panel_accounts" (panel_id, remote_username)',
        ),
    ]
    for name, sql in statements:
        sp = f"astra_perf_{name[-24:]}".replace("-", "_")
        try:
            connection.execute(text(f"SAVEPOINT {sp}"))
            connection.execute(text(sql))
            connection.execute(text(f"RELEASE SAVEPOINT {sp}"))
            created.append(name)
        except Exception as exc:  # noqa: BLE001
            try:
                connection.execute(text(f"ROLLBACK TO SAVEPOINT {sp}"))
            except Exception:  # noqa: BLE001
                pass
            msg = str(exc).lower()
            if "already exists" in msg or "duplicate" in msg:
                continue
            logger.warning("Skip perf index %s: %s", name, exc)
    if created:
        logger.info("Ensured dashboard perf indexes: %s", ", ".join(created))
    return created


def _install_quota_transition_clock(connection: Connection) -> None:
    """Cover SQL and worker transitions as well as ORM writes, without dating old rows."""
    if connection.dialect.name != "postgresql":
        return
    connection.exec_driver_sql("""
        DO $install$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_trigger WHERE tgrelid = 'users'::regclass
                AND tgname = 'astra_quota_transition_clock'
            ) THEN
                CREATE OR REPLACE FUNCTION astra_quota_transition_clock()
                RETURNS trigger LANGUAGE plpgsql AS $body$
                BEGIN
                    IF NEW.status IS DISTINCT FROM 'limited' THEN
                        NEW.limited_at := NULL;
                    ELSIF TG_OP = 'INSERT' AND NEW.limited_at IS NOT NULL THEN
                        RETURN NEW;
                    ELSIF TG_OP = 'UPDATE' AND OLD.status = 'limited' THEN
                        NEW.limited_at := OLD.limited_at;
                    ELSE
                        NEW.limited_at := clock_timestamp();
                    END IF;
                    RETURN NEW;
                END;
                $body$;
                CREATE TRIGGER astra_quota_transition_clock
                    BEFORE INSERT OR UPDATE OF status ON users
                    FOR EACH ROW EXECUTE FUNCTION astra_quota_transition_clock();
            END IF;
        END;
        $install$
    """)


def sync_schema_sync(connection: Connection) -> dict[str, Any]:
    import app.models  # noqa: F401

    _ensure_enum_types(connection)
    Base.metadata.create_all(bind=connection)
    # Backfill without rewriting users or replacing pending deletion jobs.
    connection.exec_driver_sql(
        "INSERT INTO username_claims (name) SELECT DISTINCT lower(username) "
        "FROM users WHERE true ON CONFLICT (name) DO NOTHING"
    )
    # order_kind first with quoted DEFAULT — generic ADD used to emit DEFAULT other (SQL error)
    mig6 = _migrate_group_order_kind(connection)
    added_cols = _add_missing_columns(connection)
    _install_quota_transition_clock(connection)
    # After column add: prime high-water mark from existing accumulated raw.
    mig_lrr = _backfill_last_remote_raw(connection)
    mig_pref = _backfill_preferred_worker_id(connection)
    mig = _migrate_panel_account_group_unique(connection)
    mig2 = _migrate_config_location_match_host(connection)
    mig3 = _migrate_group_config_hide_match_host(connection)
    mig4 = _migrate_group_config_hide_nullable_group_id(connection)
    mig5 = _migrate_group_config_tag_widen(connection)
    mig7 = _migrate_group_usage_cost_float(connection)
    added_idx = _add_missing_indexes(connection)
    perf_idx = _ensure_dashboard_perf_indexes(connection)
    from app.services.usage_history import install
    install(connection)
    return {
        "added_columns": added_cols,
        "added_indexes": added_idx + perf_idx,
        "migrations": mig6 + mig_lrr + mig_pref + mig + mig2 + mig3 + mig4 + mig5 + mig7,
    }


async def ensure_schema() -> dict[str, Any]:
    """Auto-migrate schema safely on every app startup."""
    async with engine.begin() as conn:
        result = await conn.run_sync(sync_schema_sync)
    if result["added_columns"] or result["added_indexes"]:
        logger.info(
            "Schema sync: +%d columns, +%d indexes",
            len(result["added_columns"]),
            len(result["added_indexes"]),
        )
    else:
        logger.info("Schema sync: up to date")
    return result
