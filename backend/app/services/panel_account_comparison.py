"""Reconcile the same PasarGuard accounts before calculating traffic growth."""

import asyncio
from bisect import bisect_left, bisect_right
import json
import logging

import httpx
from datetime import datetime, timezone

from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.adapters.base import coerce_unix_ts
from app.adapters.factory import _build_local
from app.core.database import AsyncSessionLocal
from app.models.panel import Panel, PanelType
from app.services.panel_comparison import identity

log = logging.getLogger(__name__)
INTERVAL_SECONDS = 600
SCAN_TIMEOUT = 220
MAX_CONCURRENT_SCANS = 3


def install(connection):
    connection.exec_driver_sql("""
        CREATE TABLE IF NOT EXISTS astra_comparison_jobs (
          panel_id integer PRIMARY KEY REFERENCES panels(id) ON DELETE CASCADE,
          identity_key text NOT NULL, state text NOT NULL,
          attempted_at timestamptz NOT NULL, due_at timestamptz NOT NULL
        )
    """)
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
        CREATE TABLE IF NOT EXISTS astra_comparison_discrepancies (
          panel_id integer REFERENCES panels(id) ON DELETE CASCADE,
          sampled_at timestamptz NOT NULL,
          remote_id text NOT NULL, user_id integer NOT NULL,
          remote_before bigint, remote_after bigint NOT NULL,
          astra_before bigint, astra_after bigint NOT NULL,
          catchup bigint,
          PRIMARY KEY(panel_id, sampled_at, remote_id)
        )
    """)
    connection.exec_driver_sql("""
        DO $$ BEGIN
            IF NOT EXISTS (SELECT FROM pg_attribute WHERE attrelid='astra_account_comparison_baseline'::regclass
                           AND attname='name_hash' AND NOT attisdropped) THEN
                ALTER TABLE astra_account_comparison_baseline ADD COLUMN name_hash uuid;
            END IF;
            IF NOT EXISTS (SELECT FROM pg_attribute WHERE attrelid='astra_account_comparison_runs'::regclass
                           AND attname='outside_delta' AND NOT attisdropped) THEN
                ALTER TABLE astra_account_comparison_runs ADD COLUMN outside_delta bigint,
                    ADD COLUMN outside_count integer, ADD COLUMN remote_falls integer;
            END IF;
            IF (SELECT count(*) FROM pg_attribute
                WHERE attrelid='astra_account_comparison_runs'::regclass
                  AND NOT attisdropped
                  AND attname IN (
                      'remote_total', 'remote_count', 'astra_total',
                      'astra_weighted_total', 'ahead', 'behind', 'catchup_bytes',
                      'applied_bytes', 'missing_bytes', 'excess_bytes', 'expired_bytes'
                  )) < 11 THEN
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
                  ADD COLUMN IF NOT EXISTS expired_bytes bigint;
            END IF;
        END $$
    """)


_RECORD = text("""
WITH previous AS MATERIALIZED (
    SELECT sampled_at, identity_key, remote_falls FROM astra_account_comparison_runs
    WHERE panel_id=:pid ORDER BY sampled_at DESC LIMIT 1
), remote AS MATERIALIZED (
    SELECT * FROM jsonb_to_recordset(CAST(:rows AS jsonb))
        AS r(remote_id text, name text, used bigint, online_at bigint)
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
           a.raw, a.weighted, a.name, a.last_sync_at, r.online_at, u2.status AS user_status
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
     AND b.sampled_at=p.sampled_at AND (b.name_hash IS NULL OR b.name_hash=md5(m.name)::uuid)
    WHERE p.identity_key=:identity AND p.sampled_at < :sampled
      AND p.sampled_at >= CAST(:sampled AS timestamptz) - interval '75 minutes'
), measured AS MATERIALIZED (
    SELECT *, remote-old_remote AS remote_growth, raw-old_raw AS astra_growth,
           CASE WHEN remote>=old_remote AND raw>=old_raw THEN
             least(greatest(old_remote-old_raw,0),
                   greatest((raw-old_raw)-(remote-old_remote),0))
           END AS catchup
    FROM paired
), changes AS (
    SELECT count(catchup) AS compared,
           count(*) FILTER(WHERE catchup IS NULL) AS resets,
           coalesce(sum(remote_growth) FILTER(WHERE catchup IS NOT NULL),0) AS remote,
           coalesce(sum(astra_growth) FILTER(WHERE catchup IS NOT NULL),0) AS raw,
           sum(catchup) AS catchup
    FROM measured
), discard_old_discrepancies AS (
    DELETE FROM astra_comparison_discrepancies
    WHERE panel_id=:pid AND sampled_at < CAST(:sampled AS timestamptz) - interval '48 hours'
), record_discrepancies AS (
    INSERT INTO astra_comparison_discrepancies
      (panel_id,sampled_at,remote_id,user_id,remote_before,remote_after,astra_before,astra_after,catchup)
    SELECT :pid,:sampled,remote_id,user_id,old_remote,remote,old_raw,raw,catchup
    FROM measured WHERE catchup IS NULL OR remote_growth<>astra_growth
), to_probe AS (
    SELECT m.name
    FROM matched m JOIN users u ON u.id=m.user_id
    LEFT JOIN paired p ON p.remote_id=m.remote_id
    WHERE u.status IN ('active','on_hold','limited')
      AND (
        m.online_at BETWEEN extract(epoch FROM CAST(:sampled AS timestamptz))-120
                        AND extract(epoch FROM CAST(:sampled AS timestamptz))+5
        OR (m.remote > m.raw AND (
            m.last_sync_at IS NULL OR m.last_sync_at < :sampled - interval '5 minutes'
            OR (p.old_remote>p.old_raw AND m.last_sync_at < :sampled - interval '1 minute')
        ))
      )
    ORDER BY coalesce(m.online_at >= extract(epoch FROM CAST(:sampled AS timestamptz))-120,false) DESC,
             m.remote-m.raw DESC, m.remote_id
    LIMIT 60
), remote_growth AS (
    -- Compare every stable PasarGuard id, including accounts without an Astra owner.
    SELECT sum(greatest(r.used-b.remote,0)) AS growth,
           count(*) FILTER (WHERE r.used>=b.remote) AS measured_count,
           count(*) FILTER (WHERE r.used<b.remote) AS falls
    FROM remote r CROSS JOIN previous p
    JOIN astra_account_comparison_baseline b ON b.panel_id=:pid
        AND b.remote_id=r.remote_id AND b.sampled_at=p.sampled_at
        AND b.name_hash=md5(r.name)::uuid
    WHERE p.identity_key=:identity AND r.name<>'' AND r.used IS NOT NULL
      AND p.sampled_at BETWEEN CAST(:sampled AS timestamptz)-interval '75 minutes' AND :sampled
), save_baseline AS (
    -- Zero denotes a remote-only meter. It cannot participate in an Astra pair.
    INSERT INTO astra_account_comparison_baseline(panel_id,remote_id,user_id,sampled_at,remote,raw,name_hash)
    SELECT :pid,r.remote_id,coalesce(m.user_id,0),:sampled,r.used,coalesce(m.raw,0),md5(r.name)::uuid
    FROM remote r LEFT JOIN matched m ON m.remote_id=r.remote_id
    WHERE r.used IS NOT NULL AND r.name<>''
    ON CONFLICT(panel_id,remote_id) DO UPDATE SET user_id=excluded.user_id,
        sampled_at=excluded.sampled_at,remote=excluded.remote,raw=excluded.raw,name_hash=excluded.name_hash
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
    remote_total,remote_count,astra_total,astra_weighted_total,ahead,behind,catchup_bytes,applied_bytes,missing_bytes,excess_bytes,expired_bytes,
    outside_delta,outside_count,remote_falls)
SELECT :pid,:sampled,:started,:identity,
    (SELECT sampled_at FROM previous WHERE identity_key=:identity),
    :total,(SELECT count(*) FROM remote),(SELECT count(DISTINCT name) FROM accounts),
    t.matched,c.compared,c.resets,t.remote,t.raw,t.weighted,c.remote,c.raw,
    (SELECT sum(used) FROM remote),(SELECT count(used) FROM remote),
    (SELECT coalesce(sum(raw),0) FROM astra_total),(SELECT coalesce(sum(weighted),0) FROM astra_total),
    t.ahead,t.behind,c.catchup,:applied,t.missing,t.excess,t.expired,
    CASE WHEN g.measured_count>=c.compared AND g.growth>=c.remote
              AND (SELECT remote_falls FROM previous) IS NOT NULL
         THEN g.growth-c.remote END,
    CASE WHEN g.measured_count>=c.compared AND g.growth>=c.remote
              AND (SELECT remote_falls FROM previous) IS NOT NULL
         THEN g.measured_count-c.compared END,g.falls
FROM totals t CROSS JOIN changes c CROSS JOIN remote_growth g
RETURNING matched,compared,resets,(SELECT array_agg(name) FROM to_probe) AS probe_names
""")


async def read_page(client, headers, offset):
    for attempt in range(3):
        try:
            response = await client.get("/api/users", headers=headers, timeout=12,
                                        params={"limit": 500, "offset": offset})
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as exc:
            if attempt == 2 or exc.response.status_code not in (502, 503, 504):
                raise
        except httpx.TransportError:
            if attempt == 2:
                raise
        await asyncio.sleep(1 + attempt)


async def remote_accounts(adapter, *, include_groups: bool = False):
    """Fetch pages and preserve observed coverage when the remote list moves."""
    client, headers = await adapter._authed()
    accounts = {}
    expected = None
    offset = 0
    for _ in range(500):
        data = await read_page(client, headers, offset)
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
            online_at = coerce_unix_ts(user.get("online_at") or user.get("last_online_at"))
            accounts[remote_id] = dict(remote_id=remote_id, name=name,
                                       used=used if used >= 0 else None, online_at=online_at)
            if include_groups:
                accounts[remote_id]["group_ids"] = user.get("group_ids")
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
    for attempt in range(2):
        try:
            return await save_scan(panel, started, before, rows, total)
        except DBAPIError as exc:
            if attempt or getattr(exc.orig, "sqlstate", None) not in {"40P01","40001","55P03","57014"}:
                raise
            await asyncio.sleep(1)


async def save_scan(panel, started, before, rows, total):
    async with AsyncSessionLocal() as db:
        if not await db.scalar(text("SELECT pg_try_advisory_xact_lock(64022674,:pid)"), {"pid": panel.id}):
            return
        current = await db.get(Panel, panel.id)
        if current is None or not current.is_active or identity(current) != identity(panel):
            return
        last = await db.scalar(text("SELECT max(sampled_at) FROM astra_account_comparison_runs WHERE panel_id=:pid"), {"pid": panel.id})
        if last and last >= started:
            return
        # PostgreSQL estimates JSON recordsets at a fixed small row count.
        # Use set joins here so a 40k-account scan cannot become a nested loop.
        await db.execute(text("SET LOCAL enable_nestloop = off"))
        await db.execute(text("SET LOCAL statement_timeout = '20s'"))
        applied = await reconcile(db, panel.id, rows, before)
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


async def check(panel):
    params = dict(pid=panel.id, key=identity(panel), lease=SCAN_TIMEOUT + 20)
    async with AsyncSessionLocal() as db:
        claimed = await db.scalar(text("""
            INSERT INTO astra_comparison_jobs AS j
            VALUES (:pid,:key,'reading',now(),now()+make_interval(secs=>:lease))
            ON CONFLICT(panel_id) DO UPDATE SET
                identity_key=excluded.identity_key,state='reading',
                attempted_at=excluded.attempted_at,due_at=excluded.due_at
            WHERE j.identity_key<>excluded.identity_key OR j.due_at<=now()
            RETURNING attempted_at
        """), params)
        await db.commit()
    if not claimed:
        return
    state = "ok"
    try:
        await asyncio.wait_for(scan(panel), timeout=SCAN_TIMEOUT)
    except Exception as exc:
        state = "failed"
        if isinstance(exc, httpx.HTTPStatusError):
            state = "http_" + str(exc.response.status_code)
        elif isinstance(exc, (TimeoutError, httpx.TimeoutException)):
            state = "timeout"
        elif isinstance(exc, httpx.TransportError):
            state = "connection"
        elif isinstance(exc, (ValueError, KeyError)):
            state = "invalid"
        log.warning("Account comparison unavailable panel=%s type=%s state=%s",
                    panel.id, type(exc).__name__, state)
    async with AsyncSessionLocal() as db:
        await db.execute(text("""
            UPDATE astra_comparison_jobs SET state=:state,
                due_at=(CASE WHEN :state='ok' THEN attempted_at ELSE now() END)+make_interval(secs=>:delay)
            WHERE panel_id=:pid AND attempted_at=:claimed
        """), dict(pid=panel.id, claimed=claimed, state=state,
                   delay=INTERVAL_SECONDS if state=="ok" else 300 if state in
                   ("http_401","http_403","http_429") else 90))
        await db.commit()


async def run():
    running = {}
    try:
        while True:
            try:
                for pid, task in list(running.items()):
                    if task.done():
                        del running[pid]
                        task.result()
                if len(running) < MAX_CONCURRENT_SCANS:
                    async with AsyncSessionLocal() as db:
                        panels = (await db.scalars(select(Panel).where(
                            Panel.type == PanelType.pasarguard, Panel.is_active.is_(True)
                        ).order_by(Panel.id))).all()
                        jobs = {r.panel_id:r for r in (await db.execute(text("""
                            SELECT j.panel_id,j.identity_key,j.due_at FROM astra_comparison_jobs j
                        """)))}
                        latest = {r.panel_id:r for r in (await db.execute(text("""
                            SELECT DISTINCT ON (panel_id) panel_id,identity_key,sampled_at
                            FROM astra_account_comparison_runs ORDER BY panel_id,sampled_at DESC
                        """)))}
                        db.expunge_all()
                    now = datetime.now(timezone.utc)
                    due = []
                    for panel in panels:
                        if panel.id in running:
                            continue
                        job, last = jobs.get(panel.id), latest.get(panel.id)
                        key = identity(panel)
                        if job and job.identity_key==key and job.due_at>now:
                            continue
                        previous = last.sampled_at if last and last.identity_key==key else None
                        if not job and previous and (now-previous).total_seconds()<INTERVAL_SECONDS:
                            continue
                        due.append((previous or datetime.min.replace(tzinfo=timezone.utc),panel))
                    for _, panel in sorted(due,key=lambda x:x[0])[:MAX_CONCURRENT_SCANS - len(running)]:
                        running[panel.id] = asyncio.create_task(check(panel))
            except Exception:
                log.exception("Account comparison cycle failed")
            await asyncio.sleep(8)
    finally:
        for task in running.values():
            task.cancel()
        await asyncio.gather(*running.values(), return_exceptions=True)


def hourly_totals(rows):
    """Use actual endpoints only. Never extrapolate or bridge an outage."""
    rows = [r for r in rows if r["remote_total"] is not None and r["astra_total"] is not None]
    result = []
    end = 0
    while end < len(rows) - 1 and len(result) < 24:
        last = rows[end]
        candidates = []
        for index in range(end + 1, len(rows)):
            seconds = (last["sampled_at"] - rows[index]["sampled_at"]).total_seconds()
            if seconds > 4200:
                break
            if seconds >= 3000:
                candidates.append((abs(seconds - 3600), index))
        next_duration = (last["sampled_at"] - rows[end + 1]["sampled_at"]).total_seconds()
        if not candidates and end == 0 and 0 < next_duration < 3000:
            start = end + 1
        elif not candidates:
            end += 1
            continue
        else:
            _, start = min(candidates)
        first = rows[start]
        window = rows[end:start + 1]
        complete = all(r["remote_total"] is not None and r["astra_total"] is not None
                       and r["remote_count"] == r["panel_users"] for r in window)
        missing_remote = max(
            (max(0, r["panel_users"] - r["remote_count"])
             for r in window if r["remote_count"] is not None),
            default=0,
        )
        valid = all(r["previous_at"] == older["sampled_at"] and r["compared"] > 0
                    for r, older in zip(window, window[1:]))
        steps = window[:-1]
        # Compare coverage against Astra's inventory. Remote-only accounts
        # can exist under the same PasarGuard administrator.
        unpaired_astra = max(
            max(0, r["astra_users"] - r["compared"]) for r in steps
        )
        outside_known = all(r.get("outside_delta") is not None for r in steps)
        outside = sum(r["outside_delta"] for r in steps) if outside_known else None
        uncovered = max(r["panel_users"] - r["compared"] for r in steps)
        unknown = max(
            max(0, r["panel_users"] - r["compared"] - r["outside_count"]) for r in steps
        ) if outside_known else None
        result.append(dict(
            unknown_growth=unknown if valid else None,
            outside_delta=outside if valid else None,
            outside_count=max(r["outside_count"] for r in steps) if outside_known else None,
            unpaired_remote=uncovered,
            start=first["sampled_at"], end=last["sampled_at"],
            remote=[first["remote_total"], last["remote_total"]],
            astra=[first["astra_total"], last["astra_total"]],
            counts=[first["panel_users"], last["panel_users"], first["astra_users"], last["astra_users"]],
            complete=complete and valid and uncovered == 0 and unpaired_astra == 0 and not any(r["resets"] for r in steps),
            unpaired_astra=unpaired_astra,
            compared_min=min(r["compared"] for r in steps),
            compared_max=max(r["compared"] for r in steps),
            observed_remote=sum(r["remote_delta"] for r in steps) if valid else None,
            observed_astra=sum(r["raw_delta"] for r in steps) if valid else None,
            uncertain_remote=0,
            uncertain_astra=0,
            missing_remote=missing_remote,
            paired_remote=sum(r["remote_delta"] for r in steps) if valid else None,
            paired_astra=sum(r["raw_delta"] for r in steps) if valid else None,
            catchup=None,
            panel_catchup=None,
            resets=sum(r["resets"] for r in window[:-1]),
        ))
        end = start
    return result


_WINDOW_CATCHUP = text("""
WITH windows AS (
    SELECT * FROM jsonb_to_recordset(CAST(:windows AS jsonb))
        AS w(id int, start_at timestamptz, end_at timestamptz)
), edges AS (
    SELECT w.id, d.user_id, d.remote_id, d.sampled_at,
           d.remote_before-d.astra_before AS opening,
           d.remote_after-d.astra_after AS closing,
           d.catchup IS NOT NULL AS valid
    FROM windows w JOIN astra_comparison_discrepancies d
      ON d.panel_id=:pid AND d.sampled_at>w.start_at AND d.sampled_at<=w.end_at
), continuity AS (
    SELECT *, lag(closing) OVER seq AS prior
    FROM edges WINDOW seq AS (PARTITION BY id,user_id,remote_id ORDER BY sampled_at)
), segments AS (
    SELECT *, count(*) FILTER (WHERE NOT valid OR (prior IS NOT NULL AND prior<>opening))
        OVER (PARTITION BY id,user_id,remote_id ORDER BY sampled_at) AS segment
    FROM continuity
), bounds AS (
    SELECT id, user_id, remote_id, segment,
           (array_agg(opening ORDER BY sampled_at))[1] AS first_gap,
           (array_agg(closing ORDER BY sampled_at DESC))[1] AS last_gap
    FROM segments WHERE valid GROUP BY id,user_id,remote_id,segment
)
SELECT id,
       sum(CASE WHEN segment=0 THEN greatest(0, first_gap-greatest(0,last_gap)) ELSE 0 END),
       sum(CASE WHEN segment=0 THEN greatest(0, -first_gap-greatest(0,-last_gap)) ELSE 0 END),
       sum(CASE WHEN segment>0 THEN greatest(0,last_gap-first_gap) ELSE 0 END),
       sum(CASE WHEN segment>0 THEN greatest(0,first_gap-last_gap) ELSE 0 END)
FROM bounds GROUP BY id
""")


async def apply_window_catchup(db, panel_id, hours):
    windows = [dict(id=i, start_at=h["start"].isoformat(), end_at=h["end"].isoformat())
               for i, h in enumerate(hours) if h["paired_astra"] is not None]
    if not windows:
        return
    rows = (await db.execute(_WINDOW_CATCHUP, {"pid": panel_id, "windows": json.dumps(windows)})).all()
    for i, astra, panel, uncertain_remote, uncertain_astra in rows:
        hour = hours[i]
        # A reset or lost baseline breaks attribution to the previous hour.
        # Keep the observed growth available even if the attribution fails.
        astra, panel = int(astra), int(panel)
        uncertain_remote, uncertain_astra = int(uncertain_remote), int(uncertain_astra)
        if (astra + uncertain_astra > hour["observed_astra"]
                or panel + uncertain_remote > hour["observed_remote"]):
            hour.update(complete=False, paired_remote=None, paired_astra=None)
            continue
        if uncertain_remote or uncertain_astra:
            hour["complete"] = False
        hour["uncertain_remote"] = uncertain_remote
        hour["uncertain_astra"] = uncertain_astra
        hour["catchup"] = astra
        hour["panel_catchup"] = panel
        hour["paired_astra"] = hour["observed_astra"] - astra - uncertain_astra
        hour["paired_remote"] = hour["observed_remote"] - panel - uncertain_remote


def admin_bounds(hours, runs, samples, key: str) -> None:
    """Bound the admin growth using samples on both sides of each paginated scan."""
    times = [r["sampled_at"] for r in samples]
    starts = {r["sampled_at"]: r["started_at"] for r in runs}
    for hour in hours:
        left = bisect_right(times, starts[hour["start"]]) - 1
        inner_left = bisect_left(times, hour["start"])
        inner_right = bisect_right(times, starts[hour["end"]]) - 1
        right = bisect_left(times, hour["end"])
        if left < 0 or right >= len(times) or inner_left > inner_right:
            continue
        first = samples[left]
        if not first["identity_key"].startswith(key + ":"):
            continue
        if any(
            b["identity_key"] != first["identity_key"]
            or b["remote_bytes"] < a["remote_bytes"]
            or b["lifetime"] - b["remote_bytes"] != a["lifetime"] - a["remote_bytes"]
            or (b["sampled_at"] - a["sampled_at"]).total_seconds() > 300
            for a, b in zip(samples[left:right], samples[left+1:right+1])
        ):
            continue
        hour["admin_min"] = samples[inner_right]["remote_bytes"] - samples[inner_left]["remote_bytes"]
        hour["admin_max"] = samples[right]["remote_bytes"] - first["remote_bytes"]


async def detail(db, panel):
    if panel.type != PanelType.pasarguard or db.get_bind().dialect.name != "postgresql":
        return None
    rows = (await db.execute(text("""
        SELECT sampled_at,started_at,previous_at,panel_users,scanned,astra_users,matched,
               compared,resets,remote,raw,weighted,remote_delta,raw_delta,
               remote_total,remote_count,astra_total,astra_weighted_total,ahead,behind,catchup_bytes,applied_bytes,missing_bytes,excess_bytes,expired_bytes,
               outside_delta,outside_count,remote_falls
        FROM astra_account_comparison_runs
        WHERE panel_id=:pid AND identity_key=:identity

        ORDER BY sampled_at DESC LIMIT 110
    """), dict(pid=panel.id, identity=identity(panel)))).mappings().all()
    state = await db.scalar(text("""
        SELECT CASE WHEN due_at<=now() THEN 'queued' ELSE state END
        FROM astra_comparison_jobs WHERE panel_id=:pid AND identity_key=:key
    """), dict(pid=panel.id,key=identity(panel)))
    if not state and rows and (datetime.now(timezone.utc)-rows[0]["sampled_at"]).total_seconds()<INTERVAL_SECONDS:
        state = "ok"
    state = (state or "queued") if panel.is_active else "disabled"
    if not rows:
        return {"state":state,"matched":0,"intervals":[],"stale":True}
    latest = dict(rows[0])
    hours = hourly_totals(rows)
    await apply_window_catchup(db, panel.id, hours)
    if hours:
        samples = (await db.execute(text("""
            SELECT sampled_at, identity_key, remote_bytes, lifetime FROM astra_admin_samples
            WHERE panel_id=:pid AND sampled_at BETWEEN
                CAST(:start AS timestamptz) - interval '5 minutes'
                AND CAST(:end AS timestamptz) + interval '5 minutes'
            ORDER BY sampled_at
        """), dict(pid=panel.id, start=rows[-1]["started_at"], end=rows[0]["sampled_at"]))).mappings().all()
        admin_bounds(hours, rows, samples, identity(panel))
    return {
        **latest, "state": state, "hours": hours,
        "stale": (datetime.now(timezone.utc)-latest["sampled_at"]).total_seconds() > INTERVAL_SECONDS + 300,
        "intervals": [dict(row) for row in rows if row["previous_at"] and row["compared"]],
    }
