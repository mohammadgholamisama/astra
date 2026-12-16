"""PostgreSQL metering. Capture committed increments, then roll up small batches."""
import asyncio
import logging
import os
import sys

from sqlalchemy import text

log = logging.getLogger(__name__)


def install(connection):
    if connection.dialect.name != "postgresql":
        return
    from app.services import panel_account_comparison, panel_comparison, usage_publish
    panel_comparison.install(connection)
    panel_account_comparison.install(connection)
    usage_publish.install(connection)
    run = connection.exec_driver_sql
    run("""CREATE TABLE IF NOT EXISTS astra_meter_changes (
        id bigserial PRIMARY KEY, user_id integer NOT NULL,
        panel_id integer, hour_ts bigint NOT NULL, bytes bigint NOT NULL,
        weighted bigint NOT NULL)""")
    run("""CREATE TABLE IF NOT EXISTS astra_raw_hours (
        user_id integer REFERENCES users(id) ON DELETE CASCADE,
        hour_ts bigint NOT NULL, bytes bigint NOT NULL,
        PRIMARY KEY(user_id, hour_ts))""")
    run("""CREATE INDEX IF NOT EXISTS ix_astra_raw_hour ON astra_raw_hours(hour_ts)""")
    run("""CREATE TABLE IF NOT EXISTS astra_panel_weighted_hours (
        panel_id integer REFERENCES panels(id) ON DELETE CASCADE,
        hour_ts bigint NOT NULL, bytes bigint NOT NULL,
        PRIMARY KEY(panel_id, hour_ts))""")
    run("""CREATE INDEX IF NOT EXISTS ix_astra_weighted_hour ON astra_panel_weighted_hours(hour_ts)""")
    run("""CREATE TABLE IF NOT EXISTS astra_meter_coverage (
        hour_ts bigint PRIMARY KEY, first_seen timestamptz NOT NULL,
        last_seen timestamptz NOT NULL)""")
    run("""CREATE TABLE IF NOT EXISTS astra_unallocated_panel_usage (
        panel_id integer REFERENCES panels(id) ON DELETE CASCADE,
        received_hour_ts bigint NOT NULL, raw_bytes bigint NOT NULL,
        weighted_bytes bigint NOT NULL, PRIMARY KEY(panel_id, received_hour_ts))""")
    install_growth_capture(connection)


def install_growth_capture(connection):
    run = connection.exec_driver_sql
    run("""DO $$ BEGIN
        IF NOT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid='astra_meter_changes'::regclass
                       AND attname='user_weighted' AND NOT attisdropped) THEN
            ALTER TABLE astra_meter_changes ADD COLUMN IF NOT EXISTS user_weighted bigint;
        END IF;
    END $$""")
    run("ALTER TABLE astra_meter_changes ADD COLUMN IF NOT EXISTS received_hour_ts bigint")
    run("""
    CREATE OR REPLACE FUNCTION astra_capture_growth() RETURNS trigger
    LANGUAGE plpgsql AS $$
    DECLARE
        base bigint := coalesce(OLD.used_traffic, 0);
        received_hour bigint := floor(extract(epoch from statement_timestamp()) / 3600)::bigint * 3600;
        h bigint := 0;
        sibling bigint;
        growth bigint;
        weighted_growth bigint;
        billable boolean;
    BEGIN
        -- Changes to the published total can be recounts or corrections.
        IF TG_TABLE_NAME = 'users' THEN
            RETURN NEW;
        END IF;
        IF nullif(trim(NEW.remote_username), '') IS NOT NULL THEN
            SELECT max(used_traffic) INTO sibling FROM panel_accounts
            WHERE user_id = NEW.user_id AND panel_id = NEW.panel_id
              AND id <> NEW.id AND lower(trim(remote_username)) = lower(trim(NEW.remote_username));
            base := greatest(base, coalesce(sibling, 0));
        END IF;
        growth := NEW.used_traffic - base;
        IF growth > 0 THEN
            -- A counter increase belongs to an hour only when both readings
            -- bound it within that hour. Keep restored/untimed growth for quota.
            IF OLD.last_remote_raw = OLD.used_traffic
               AND NEW.last_remote_raw = NEW.used_traffic
               AND NEW.last_sync_at > OLD.last_sync_at
               AND NEW.last_sync_at <= statement_timestamp() + interval '30 seconds'
               AND floor(extract(epoch from NEW.last_sync_at)/3600)
                 = floor(extract(epoch from OLD.last_sync_at)/3600) THEN
                h := floor(extract(epoch from NEW.last_sync_at)/3600)::bigint * 3600;
            END IF;
            weighted_growth :=
                round(greatest(0, NEW.used_traffic-coalesce(NEW.coeff_anchor_raw,0)) * coalesce(NEW.applied_coefficient, 1))::bigint
                - round(greatest(0, base-coalesce(NEW.coeff_anchor_raw,0)) * coalesce(NEW.applied_coefficient, 1))::bigint;
            SELECT status IN ('active', 'on_hold', 'limited') AND
                (expire IS NULL OR expire <= 0 OR expire > extract(epoch FROM statement_timestamp()))
            INTO billable FROM users WHERE id = NEW.user_id;
            INSERT INTO astra_meter_changes(user_id, panel_id, hour_ts, bytes, weighted, user_weighted, received_hour_ts)
            VALUES (NEW.user_id, NEW.panel_id, h, growth, weighted_growth,
                    CASE WHEN billable AND h > 0 THEN weighted_growth END, received_hour);
        END IF;
        RETURN NEW;
    END $$""")
    for table in ("users", "panel_accounts"):
        run(f"""DO $$ BEGIN
            IF NOT EXISTS (SELECT 1 FROM pg_trigger WHERE tgname='astra_growth'
                    AND tgrelid='{table}'::regclass) THEN
                CREATE TRIGGER astra_growth BEFORE UPDATE OF used_traffic ON {table}
                FOR EACH ROW WHEN (NEW.used_traffic > coalesce(OLD.used_traffic, 0))
                EXECUTE FUNCTION astra_capture_growth();
            END IF;
        END $$""")


_FLUSH = """
WITH moved AS (
    DELETE FROM astra_meter_changes WHERE id IN
        (SELECT id FROM astra_meter_changes ORDER BY id LIMIT 20000)
    RETURNING *
), publish AS (
    INSERT INTO astra_usage_publish_pending(user_id)
    SELECT DISTINCT m.user_id FROM moved m
    JOIN users u ON u.id=m.user_id WHERE m.panel_id IS NOT NULL
    ORDER BY m.user_id
    ON CONFLICT(user_id) DO UPDATE SET revision=excluded.revision
), users_written AS (
    INSERT INTO usage_hour_buckets(user_id,hour_ts,raw_bytes,active_seconds,sample_count,peak_bps)
    SELECT m.user_id,m.hour_ts,sum(m.user_weighted),0,count(*),0 FROM moved m
    JOIN users u ON u.id=m.user_id WHERE m.user_weighted > 0 GROUP BY 1,2
    ON CONFLICT (user_id,hour_ts) DO UPDATE SET
        raw_bytes=usage_hour_buckets.raw_bytes+excluded.raw_bytes,
        sample_count=usage_hour_buckets.sample_count+excluded.sample_count
), raw_written AS (
    INSERT INTO astra_raw_hours(user_id,hour_ts,bytes)
    SELECT m.user_id,m.hour_ts,sum(m.bytes) FROM moved m
    JOIN users u ON u.id=m.user_id WHERE m.panel_id IS NOT NULL AND m.hour_ts > 0 GROUP BY 1,2
    ON CONFLICT (user_id,hour_ts) DO UPDATE SET bytes=astra_raw_hours.bytes+excluded.bytes
), panel_totals AS (
    SELECT m.panel_id,m.hour_ts,sum(m.bytes) AS raw,sum(m.weighted) AS weighted
    FROM moved m JOIN panels p ON p.id=m.panel_id GROUP BY 1,2
), accumulated AS (
    INSERT INTO astra_panel_growth(panel_id,raw,weighted)
    SELECT panel_id,sum(raw),sum(weighted) FROM panel_totals GROUP BY panel_id
    ON CONFLICT (panel_id) DO UPDATE SET raw=astra_panel_growth.raw+excluded.raw,
        weighted=astra_panel_growth.weighted+excluded.weighted
), unallocated AS (
    INSERT INTO astra_unallocated_panel_usage(panel_id,received_hour_ts,raw_bytes,weighted_bytes)
    SELECT m.panel_id,m.received_hour_ts,sum(m.bytes),sum(m.weighted)
    FROM moved m JOIN panels p ON p.id=m.panel_id
    WHERE m.hour_ts=0 AND m.received_hour_ts IS NOT NULL GROUP BY 1,2
    ON CONFLICT(panel_id,received_hour_ts) DO UPDATE SET
        raw_bytes=astra_unallocated_panel_usage.raw_bytes+excluded.raw_bytes,
        weighted_bytes=astra_unallocated_panel_usage.weighted_bytes+excluded.weighted_bytes
), weighted_written AS (
    INSERT INTO astra_panel_weighted_hours(panel_id,hour_ts,bytes)
    SELECT panel_id,hour_ts,weighted FROM panel_totals WHERE hour_ts > 0
    ON CONFLICT (panel_id,hour_ts) DO UPDATE SET bytes=astra_panel_weighted_hours.bytes+excluded.bytes
), panel_written AS (
    INSERT INTO panel_usage_hour_buckets
        (panel_id,hour_ts,raw_bytes,active_seconds,sample_count,peak_bps,online_sum,online_peak)
    SELECT panel_id,hour_ts,raw,0,0,0,0,0 FROM panel_totals WHERE hour_ts > 0
    ON CONFLICT (panel_id,hour_ts) DO UPDATE SET
        raw_bytes=panel_usage_hour_buckets.raw_bytes+excluded.raw_bytes
)
SELECT count(*) FROM moved
"""


async def flush():
    from app.core.database import AsyncSessionLocal
    async with AsyncSessionLocal() as db:
        await db.execute(text("SET LOCAL lock_timeout='1500ms'"))
        if not await db.scalar(text("SELECT pg_try_advisory_xact_lock(64022670)")):
            return 0
        count = await db.scalar(text(_FLUSH))
        await db.execute(text("""
            INSERT INTO astra_meter_coverage VALUES
            (floor(extract(epoch from now()) / 3600)::bigint*3600,now(),now())
            ON CONFLICT(hour_ts) DO UPDATE SET last_seen=excluded.last_seen
        """))
        await db.commit()
        return count


async def run():
    from app.core.database import _IS_SQLITE
    if _IS_SQLITE:
        return
    # Busy bulk-sync tasks may block the background event loop for tens of
    # seconds. Keep the meter on its own loop and a small independent pool.
    if sys.platform != "linux":
        return await _worker()
    while True:
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "app.services.usage_history", str(os.getpid()),
                env={**os.environ, "DB_POOL_SIZE": "3", "DB_MAX_OVERFLOW": "1"},
            )
            try:
                code = await proc.wait()
                log.warning("Meter subprocess exited (%s), restarting", code)
            finally:
                if proc.returncode is None:
                    proc.terminate()
                    await proc.wait()
        except Exception:
            log.exception("Could not supervise meter")
        await asyncio.sleep(5)


async def _worker():
    from app.services import panel_account_comparison, panel_comparison, usage_publish
    comparisons = [
        asyncio.create_task(panel_comparison.run(), name="astra-admin-comparison"),
        asyncio.create_task(panel_account_comparison.run(), name="astra-account-comparison"),
        asyncio.create_task(usage_publish.run(), name="astra-usage-publish"),
    ]
    try:
        await _drain_loop()
    finally:
        for task in comparisons:
            task.cancel()
        await asyncio.gather(*comparisons, return_exceptions=True)


async def _drain_loop():
    while True:
        try:
            n = await asyncio.wait_for(flush(), timeout=12)
        except Exception:
            log.exception("Meter rollup failed, pending rows retained")
            n = 0
        await asyncio.sleep(0.5 if n == 20000 else 2)



async def _main(parent):
    task = asyncio.create_task(_worker())
    while os.getppid() == parent:
        done, _ = await asyncio.wait([task], timeout=5)
        if done:
            return await task
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    asyncio.run(_main(int(sys.argv[1])))
