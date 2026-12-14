"""Reconcile the same PasarGuard accounts before calculating traffic growth."""

import asyncio
import json
import logging
from datetime import datetime, timezone

from sqlalchemy import select, text

from app.adapters.factory import _build_local
from app.core.database import AsyncSessionLocal
from app.models.panel import Panel, PanelType
from app.services.panel_comparison import identity

log = logging.getLogger(__name__)
INTERVAL_SECONDS = 3600
SCAN_TIMEOUT = 150


def install(connection):
    connection.exec_driver_sql("""
        CREATE TABLE IF NOT EXISTS astra_account_comparison_runs (
          panel_id integer REFERENCES panels(id) ON DELETE CASCADE,
          sampled_at timestamptz NOT NULL, started_at timestamptz NOT NULL,
          identity_key text NOT NULL, previous_at timestamptz,
          panel_users integer NOT NULL, scanned integer NOT NULL, astra_users integer NOT NULL,
          matched integer NOT NULL, compared integer NOT NULL, resets integer NOT NULL,
          remote bigint NOT NULL, raw bigint NOT NULL, weighted bigint NOT NULL,
          remote_delta bigint NOT NULL, raw_delta bigint NOT NULL,
          PRIMARY KEY(panel_id, sampled_at)
        )
    """)
    connection.exec_driver_sql("""
        CREATE TABLE IF NOT EXISTS astra_account_comparison_baseline (
          panel_id integer REFERENCES panels(id) ON DELETE CASCADE,
          remote_id text NOT NULL, user_id integer NOT NULL,
          sampled_at timestamptz NOT NULL, remote bigint NOT NULL, raw bigint NOT NULL,
          PRIMARY KEY(panel_id, remote_id)
        )
    """)
    connection.exec_driver_sql("""
        ALTER TABLE astra_account_comparison_runs
          ADD COLUMN IF NOT EXISTS remote_total bigint,
          ADD COLUMN IF NOT EXISTS remote_count integer,
          ADD COLUMN IF NOT EXISTS astra_total bigint,
          ADD COLUMN IF NOT EXISTS astra_weighted_total bigint,
          ADD COLUMN IF NOT EXISTS ahead integer,
          ADD COLUMN IF NOT EXISTS behind integer,
          ADD COLUMN IF NOT EXISTS catchup_bytes bigint,
          ADD COLUMN IF NOT EXISTS applied_bytes bigint,
          ADD COLUMN IF NOT EXISTS missing_bytes bigint,
          ADD COLUMN IF NOT EXISTS excess_bytes bigint,
          ADD COLUMN IF NOT EXISTS expired_bytes bigint
    """)


_RECORD = text("""
WITH previous AS MATERIALIZED (
    SELECT sampled_at, identity_key FROM astra_account_comparison_runs
    WHERE panel_id=:pid ORDER BY sampled_at DESC LIMIT 1
), remote AS MATERIALIZED (
    SELECT * FROM jsonb_to_recordset(CAST(:rows AS jsonb))
        AS r(remote_id text, name text, used bigint)
), unique_remote AS (
    SELECT name FROM remote GROUP BY name HAVING count(*)=1
), accounts AS MATERIALIZED (
    SELECT pa.id, lower(trim(pa.remote_username)) AS name, pa.user_id, pa.last_sync_at,
           pa.remote_id, coalesce(pa.used_traffic,0) AS raw, pa.status,
           coalesce(pa.coeff_anchor_weighted,0)
             + round(greatest(0,pa.used_traffic-coalesce(pa.coeff_anchor_raw,0))
               * coalesce(pa.applied_coefficient,1))::bigint AS weighted
    FROM panel_accounts pa
    WHERE pa.panel_id=:pid AND pa.status IN ('active','pending','error')
      AND nullif(trim(pa.remote_username),'') IS NOT NULL
), unique_owner AS (
    SELECT name FROM accounts GROUP BY name HAVING count(DISTINCT user_id)=1
), matched AS MATERIALIZED (
    SELECT DISTINCT ON (r.remote_id) r.remote_id, a.user_id, r.used AS remote,
           a.raw, a.weighted, a.name, a.last_sync_at, u2.status AS user_status
    FROM remote r JOIN unique_remote ru ON ru.name=r.name
    JOIN unique_owner u ON u.name=r.name
    JOIN accounts a ON a.name=r.name JOIN users u2 ON u2.id=a.user_id
    WHERE r.used IS NOT NULL
      AND (a.remote_id IS NULL OR a.remote_id !~ '^[0-9]+$' OR a.remote_id=r.remote_id)
    ORDER BY r.remote_id, a.raw DESC, a.weighted DESC, (a.status='active') DESC, a.id
), paired AS MATERIALIZED (
    SELECT m.*, b.remote AS old_remote, b.raw AS old_raw
    FROM matched m CROSS JOIN previous p
    JOIN astra_account_comparison_baseline b
      ON b.panel_id=:pid AND b.remote_id=m.remote_id AND b.user_id=m.user_id
     AND b.sampled_at=p.sampled_at
    WHERE p.identity_key=:identity AND p.sampled_at < :sampled
      AND p.sampled_at >= CAST(:sampled AS timestamptz) - interval '75 minutes'
), changes AS (
    SELECT count(*) FILTER(WHERE remote>=old_remote AND raw>=old_raw) AS compared,
           count(*) FILTER(WHERE remote<old_remote OR raw<old_raw) AS resets,
           coalesce(sum(remote-old_remote) FILTER(WHERE remote>=old_remote AND raw>=old_raw),0) AS remote,
           coalesce(sum(raw-old_raw) FILTER(WHERE remote>=old_remote AND raw>=old_raw),0) AS raw,
           -- Only the increase beyond new remote traffic, bounded by the
           -- prior deficit, can be identified as catch-up by these snapshots.
           sum(least(greatest(old_remote-old_raw,0),
                     greatest((raw-old_raw)-(remote-old_remote),0)))
               FILTER(WHERE remote>=old_remote AND raw>=old_raw) AS catchup
    FROM paired
), to_probe AS (
    SELECT m.name
    FROM matched m JOIN users u ON u.id=m.user_id
    LEFT JOIN paired p ON p.remote_id=m.remote_id
    WHERE m.remote > m.raw AND u.status IN ('active','on_hold','limited')
      AND (
        m.last_sync_at IS NULL OR m.last_sync_at < :sampled - interval '5 minutes'
        OR (p.old_remote>p.old_raw AND m.last_sync_at < :sampled - interval '1 minute')
      )
    ORDER BY m.remote-m.raw DESC, m.remote_id
    LIMIT 60
), save_baseline AS (
    INSERT INTO astra_account_comparison_baseline(panel_id,remote_id,user_id,sampled_at,remote,raw)
    SELECT :pid,remote_id,user_id,:sampled,remote,raw FROM matched
    ON CONFLICT(panel_id,remote_id) DO UPDATE SET user_id=excluded.user_id,
        sampled_at=excluded.sampled_at,remote=excluded.remote,raw=excluded.raw
), totals AS (
    SELECT count(*) AS matched, coalesce(sum(remote),0) AS remote,
           coalesce(sum(raw),0) AS raw, coalesce(sum(weighted),0) AS weighted,
           count(*) FILTER(WHERE remote>raw) AS ahead,
           count(*) FILTER(WHERE raw>remote) AS behind,
           coalesce(sum(greatest(remote-raw,0)),0) AS missing,
           coalesce(sum(greatest(raw-remote,0)),0) AS excess,
           coalesce(sum(greatest(remote-raw,0)) FILTER(WHERE user_status='expired'),0) AS expired
    FROM matched
), astra_total AS (
    SELECT DISTINCT ON (user_id,name) raw, weighted
    FROM accounts ORDER BY user_id,name,raw DESC,weighted DESC,(status='active') DESC,id
)
INSERT INTO astra_account_comparison_runs(panel_id,sampled_at,started_at,identity_key,
    previous_at,panel_users,scanned,astra_users,matched,compared,resets,remote,raw,weighted,remote_delta,raw_delta,
    remote_total,remote_count,astra_total,astra_weighted_total,ahead,behind,catchup_bytes,applied_bytes,missing_bytes,excess_bytes,expired_bytes)
SELECT :pid,:sampled,:started,:identity,
    (SELECT sampled_at FROM previous WHERE identity_key=:identity),
    :total,(SELECT count(*) FROM remote),(SELECT count(DISTINCT name) FROM accounts),
    t.matched,c.compared,c.resets,t.remote,t.raw,t.weighted,c.remote,c.raw,
    (SELECT sum(used) FROM remote),(SELECT count(used) FROM remote),
    (SELECT coalesce(sum(raw),0) FROM astra_total),(SELECT coalesce(sum(weighted),0) FROM astra_total),
    t.ahead,t.behind,c.catchup,:applied,t.missing,t.excess,t.expired
FROM totals t CROSS JOIN changes c
RETURNING matched,compared,resets,(SELECT array_agg(name) FROM to_probe) AS probe_names
""")


async def remote_accounts(adapter):
    """Fetch pages and preserve observed coverage when the remote list moves."""
    client, headers = await adapter._authed()
    accounts = {}
    expected = None
    offset = 0
    for _ in range(500):
        response = await client.get(
            "/api/users", headers=headers, timeout=9,
            params={"limit": 500, "offset": offset},
        )
        response.raise_for_status()
        data = response.json()
        users = data["users"]
        total = data.get("total", data.get("total_users"))
        if total is not None:
            expected = int(total)
        offset += len(users)
        for user in users:
            remote_id = str(int(user["id"]))
            name = user["username"].strip().lower()
            used = user.get("used_traffic")
            prev = accounts.get(remote_id)
            if prev is not None and prev["name"] != name:
                # The identity changed between pages. Skip either meter.
                name, used = "", None
            used = int(used) if used is not None else -1
            accounts[remote_id] = dict(remote_id=remote_id, name=name, used=used if used >= 0 else None)
        if not users or (expected is not None and offset >= expected):
            reported = max(len(accounts), expected or 0)
            if len(accounts) < reported * .95:
                raise ValueError("Remote pagination coverage too low")
            return list(accounts.values()), reported
        await asyncio.sleep(.075)
    raise ValueError("Too many remote pages")


async def versions(db, pid):
    # No locks or open transactions during the remote HTTP requests.
    return dict((await db.execute(text("""
        SELECT id,xmin::text FROM panel_accounts WHERE panel_id=:pid
    """), {"pid": pid})).all())


async def reconcile(db, pid, rows, before):
    """Apply only live, unambiguous increases. Existing growth trigger queues recount."""
    from collections import Counter
    from app.services.orchestrator import remote_belongs_to_astra_user

    counts = Counter(r["name"] for r in rows)
    meters = {r["name"]: r for r in rows if r["name"] and counts[r["name"]] == 1
              and r["used"] is not None and r["used"] > 0}
    candidates = await db.execute(text("""
        WITH owners AS (
            SELECT lower(trim(remote_username)) AS name,
                   max(remote_id) FILTER (WHERE remote_id ~ '^[0-9]+$') AS numeric_id
            FROM panel_accounts WHERE panel_id=:pid AND status IN ('active','pending','error')
            GROUP BY 1 HAVING count(DISTINCT user_id)=1
              AND count(DISTINCT remote_id) FILTER (WHERE remote_id ~ '^[0-9]+$')<=1
              AND bool_and(status='active' AND error_message IS NULL)
              AND bool_and(remote_id IS NOT NULL AND
                  (remote_id ~ '^[0-9]+$' OR lower(trim(remote_id))=lower(trim(remote_username))))
        )
        -- One canonical row per remote, mirroring the quota deduplication order.
        SELECT DISTINCT ON (o.name) a.id, a.xmin::text AS rev,
               coalesce(o.numeric_id,a.remote_id) AS remote_id, a.remote_username,
               a.used_traffic, u.username, u.id AS uid, u.xmin::text AS user_rev
        FROM panel_accounts a JOIN users u ON u.id=a.user_id
        JOIN owners o ON o.name=lower(trim(a.remote_username))
        WHERE a.panel_id=:pid AND a.status='active' AND a.error_message IS NULL
          AND u.status IN ('active','on_hold','limited')
          AND (u.expire IS NULL OR u.expire<=0 OR u.expire>extract(epoch FROM now()))
        ORDER BY o.name,a.used_traffic DESC NULLS LAST,
                 coalesce(a.applied_coefficient,1) DESC,a.id
    """), {"pid": pid})
    updates = []
    for a in candidates:
        name = a.remote_username.strip().lower()
        r = meters.get(name)
        if not r or before.get(a.id) != a.rev or r["used"] <= (a.used_traffic or 0):
            continue
        # Older integrations store the literal username as the remote key.
        key = str(a.remote_id or "").strip()
        if key != r["remote_id"] and (key.isdecimal() or key.lower() != name):
            continue
        if not remote_belongs_to_astra_user(a.username, name):
            continue
        updates.append(dict(id=a.id, rev=a.rev, uid=a.uid, urev=a.user_rev,
                            old=a.used_traffic or 0, used=r["used"]))
    if not updates:
        return 0
    # Skip changes during collection, concurrent renewals, and locked accounts.
    return int(await db.scalar(text("""
        WITH locked AS MATERIALIZED (
            SELECT a.id, x.used, x.old FROM jsonb_to_recordset(CAST(:updates AS jsonb))
                AS x(id int, rev text, uid int, urev text, old bigint, used bigint)
            JOIN panel_accounts a ON a.id=x.id AND a.xmin::text=x.rev
            JOIN users u ON u.id=x.uid AND u.xmin::text=x.urev
            WHERE a.panel_id=:pid AND a.user_id=u.id
              AND coalesce(a.last_remote_raw,0)<=x.used
            ORDER BY u.id,a.id FOR NO KEY UPDATE OF u,a SKIP LOCKED
        ), changed AS (
            UPDATE panel_accounts a SET used_traffic=l.used, last_remote_raw=l.used,
                last_sync_at=clock_timestamp()
            FROM locked l WHERE a.id=l.id AND coalesce(a.used_traffic,0)=l.old
            RETURNING l.used-l.old AS growth
        )
        SELECT coalesce(sum(growth),0) FROM changed
    """), {"pid": pid, "updates": json.dumps(updates)}))


async def scan(panel):
    started = datetime.now(timezone.utc)
    async with AsyncSessionLocal() as db:
        before = await versions(db, panel.id)
    adapter = _build_local(panel)
    try:
        rows, total = await remote_accounts(adapter)
    finally:
        await adapter.close()
    async with AsyncSessionLocal() as db:
        if not await db.scalar(text("SELECT pg_try_advisory_xact_lock(64022674,:pid)"), {"pid": panel.id}):
            return
        current = await db.get(Panel, panel.id)
        if current is None or not current.is_active or identity(current) != identity(panel):
            return
        last = await db.scalar(text("SELECT max(sampled_at) FROM astra_account_comparison_runs WHERE panel_id=:pid"), {"pid": panel.id})
        if last and last >= started:
            return
        applied = await reconcile(db, panel.id, rows, before)
        # PostgreSQL estimates JSON recordsets at a fixed small row count.
        # Use set joins here so a 40k-account scan cannot become a nested loop.
        await db.execute(text("SET LOCAL enable_nestloop = off"))
        sampled = await db.scalar(text("SELECT clock_timestamp()"))
        worker_id = current.worker_id
        result = await db.execute(_RECORD, dict(
            pid=panel.id, rows=json.dumps(rows, separators=(",", ":")),
            started=started, applied=applied, sampled=sampled, identity=identity(panel), total=total,
        ))
        matched, compared, resets, probe_names = result.one()
        await db.commit()
    if worker_id and probe_names:
        from app.services.usage_priority import enqueue_probe

        def enqueue():
            for name in probe_names:
                enqueue_probe(worker_id=worker_id, panel_id=panel.id,
                              remote_username=name, ttl=180.0, boost=True)

        await asyncio.to_thread(enqueue)
        log.info("Account comparison panel=%s matched=%s compared=%s resets=%s",
                 panel.id, matched, compared, resets)


async def run():
    while True:
        try:
            async with AsyncSessionLocal() as db:
                panels = (await db.scalars(select(Panel).where(
                    Panel.type == PanelType.pasarguard, Panel.is_active.is_(True)
                ).order_by(Panel.id))).all()
                ages = dict((await db.execute(text("""
                    SELECT panel_id,max(sampled_at) FROM astra_account_comparison_runs GROUP BY 1
                """))).all())
                panels.sort(key=lambda p: ages.get(p.id, datetime.min.replace(tzinfo=timezone.utc)))
                db.expunge_all()
            # Stagger scans evenly. The same panel never has parallel requests.
            slots = asyncio.Semaphore(2)

            async def check(panel, delay):
                await asyncio.sleep(delay)
                async with slots:
                    try:
                        await asyncio.wait_for(scan(panel), timeout=SCAN_TIMEOUT)
                    except Exception as exc:
                        log.warning("Account comparison unavailable panel=%s type=%s",
                                    panel.id, type(exc).__name__)

            spacing = INTERVAL_SECONDS / max(1, len(panels))
            await asyncio.gather(asyncio.sleep(INTERVAL_SECONDS), *(
                check(panel, n * spacing) for n, panel in enumerate(panels)
            ))
        except Exception:
            log.exception("Account comparison cycle failed")
            await asyncio.sleep(30)


async def detail(db, panel):
    if panel.type != PanelType.pasarguard or db.get_bind().dialect.name != "postgresql":
        return None
    rows = (await db.execute(text("""
        SELECT sampled_at,started_at,previous_at,panel_users,scanned,astra_users,matched,
               compared,resets,remote,raw,weighted,remote_delta,raw_delta,
               remote_total,remote_count,astra_total,astra_weighted_total,ahead,behind,catchup_bytes,applied_bytes,missing_bytes,excess_bytes,expired_bytes
        FROM astra_account_comparison_runs
        WHERE panel_id=:pid AND identity_key=:identity
          AND sampled_at>=now()-interval '48 hours'
        ORDER BY sampled_at DESC LIMIT 110
    """), dict(pid=panel.id, identity=identity(panel)))).mappings().all()
    if not rows:
        return None
    latest = dict(rows[0])
    return {
        **latest,
        "stale": (datetime.now(timezone.utc)-latest["sampled_at"]).total_seconds() > INTERVAL_SECONDS + 900,
        "intervals": [dict(row) for row in rows if row["previous_at"] and row["compared"]],
    }
