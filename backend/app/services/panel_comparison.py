"""Paired PasarGuard administrator and Astra panel meter readings."""
import asyncio
import hashlib
import logging
from datetime import datetime, timezone

from sqlalchemy import select, text

from app.adapters.factory import _build_local
from app.core.database import AsyncSessionLocal
from app.models.panel import Panel, PanelType

log = logging.getLogger(__name__)


def install(connection):
    connection.exec_driver_sql("""
        CREATE TABLE IF NOT EXISTS astra_admin_samples (
          panel_id integer REFERENCES panels(id) ON DELETE CASCADE,
          sampled_at timestamptz NOT NULL DEFAULT clock_timestamp(),
          identity_key text NOT NULL, remote_bytes bigint NOT NULL,
          lifetime bigint NOT NULL, remote_users integer, raw bigint NOT NULL,
          weighted bigint NOT NULL, PRIMARY KEY(panel_id,sampled_at)
        )""")
    connection.exec_driver_sql("""
        CREATE TABLE IF NOT EXISTS astra_panel_growth (
          panel_id integer PRIMARY KEY REFERENCES panels(id) ON DELETE CASCADE,
          raw bigint NOT NULL, weighted bigint NOT NULL
        )""")


def identity(panel):
    key = f"{panel.base_url.rstrip('/')}|{panel.username or ''}"
    return hashlib.sha256(key.encode()).hexdigest()


async def _read(panel):
    adapter = _build_local(panel)
    try:
        client, headers = await adapter._authed()
        response = await client.get("/api/admin", headers=headers, timeout=7)
        response.raise_for_status()
        data = response.json()
        used = int(data["used_traffic"])
        lifetime = int(data.get("lifetime_used_traffic") or used)
        if used < 0 or lifetime < used or not data.get("id"):
            return
        key = identity(panel) + ":" + str(data["id"])
        async with AsyncSessionLocal() as db:
            await db.execute(text("""
                INSERT INTO astra_admin_samples(panel_id,identity_key,remote_bytes,
                    lifetime,remote_users,raw,weighted)
                SELECT :pid,:key,:used,:lifetime,:users,
                    coalesce(g.raw,0)+q.raw,coalesce(g.weighted,0)+q.weighted
                FROM (SELECT coalesce(sum(bytes),0) raw,coalesce(sum(weighted),0) weighted
                      FROM astra_meter_changes WHERE panel_id=:pid) q
                LEFT JOIN astra_panel_growth g ON g.panel_id=:pid
            """), dict(pid=panel.id, key=key, used=used, lifetime=lifetime,
                       users=data.get("total_users")))
            await db.commit()
    finally:
        await adapter.close()


async def collect():
    async with AsyncSessionLocal() as db:
        panels = (await db.scalars(select(Panel).where(
            Panel.type == PanelType.pasarguard, Panel.is_active.is_(True)
        ).order_by(Panel.id))).all()
        db.expunge_all()
    slots = asyncio.Semaphore(5)

    async def one(panel):
        async with slots:
            try:
                await asyncio.wait_for(_read(panel), 10)
            except Exception as exc:
                log.info("Admin counter unavailable panel=%s type=%s", panel.id, type(exc).__name__)

    await asyncio.gather(*(one(p) for p in panels))


async def run():
    while True:
        try:
            await collect()
        except Exception:
            log.exception("Admin comparison cycle failed")
        await asyncio.sleep(90)


async def summary(db, panel):
    """Current administrator total, separate from account-level comparisons."""
    if panel.type != PanelType.pasarguard or db.get_bind().dialect.name != "postgresql":
        return None
    row = (await db.execute(text("""
        SELECT sampled_at, identity_key, remote_bytes AS remote, remote_users AS users, lifetime
        FROM astra_admin_samples WHERE panel_id=:pid
        ORDER BY sampled_at DESC LIMIT 1
    """), {"pid": panel.id})).mappings().one_or_none()
    if row is None or not row["identity_key"].startswith(identity(panel) + ":"):
        return None
    return dict(sampled_at=row["sampled_at"], remote=row["remote"], users=row["users"],
                lifetime=row["lifetime"], windows=[],
                stale=(datetime.now(timezone.utc)-row["sampled_at"]).total_seconds() > 300)


async def hourly_registration_excess(db, start: int, end: int) -> dict:
    """Find recorded bytes that exceed even a wider upstream interval.

    Only compare a closed hour bracketed by continuous observations of the
    same administrator counter. Small reporting lags remain in the chart.
    """
    if db.get_bind().dialect.name != "postgresql":
        return {}
    rows = (await db.execute(text("""
        SELECT b.panel_id, p.name, b.hour_ts, b.raw_bytes - (r.lifetime-l.lifetime) AS excess
        FROM panel_usage_hour_buckets b JOIN panels p ON p.id=b.panel_id
        JOIN LATERAL (
            SELECT sampled_at, identity_key, lifetime
            FROM astra_admin_samples WHERE panel_id=b.panel_id
              AND sampled_at BETWEEN to_timestamp(b.hour_ts-180) AND to_timestamp(b.hour_ts)
            ORDER BY sampled_at DESC LIMIT 1
        ) l ON true
        JOIN LATERAL (
            SELECT sampled_at, identity_key, lifetime
            FROM astra_admin_samples WHERE panel_id=b.panel_id
              AND sampled_at BETWEEN to_timestamp(b.hour_ts+3600) AND to_timestamp(b.hour_ts+3780)
            ORDER BY sampled_at LIMIT 1
        ) r ON r.identity_key=l.identity_key AND r.lifetime>=l.lifetime
        WHERE b.hour_ts>=:start AND b.hour_ts<:end
          AND b.raw_bytes >= 10737418240 + (r.lifetime-l.lifetime)
          AND b.raw_bytes/2 > r.lifetime-l.lifetime
          AND NOT EXISTS (
              SELECT 1 FROM (
                  SELECT identity_key, lifetime, sampled_at,
                         lag(lifetime) OVER w AS prior_lifetime,
                         lag(sampled_at) OVER w AS prior_sample
                  FROM astra_admin_samples WHERE panel_id=b.panel_id
                    AND sampled_at BETWEEN l.sampled_at AND r.sampled_at
                  WINDOW w AS (ORDER BY sampled_at)
              ) samples
              WHERE identity_key<>l.identity_key OR lifetime<prior_lifetime
                 OR sampled_at-prior_sample > interval '6 minutes'
          )
        ORDER BY b.hour_ts, excess DESC, b.panel_id
    """), {"start": start, "end": end})).all()
    by_hour = {}
    for pid, name, hour, excess in rows:
        by_hour.setdefault(int(hour), []).append({
            "panel_id": int(pid), "name": name, "raw_bytes": int(excess),
        })
    return by_hour


async def detail(db, panel):
    if panel.type != PanelType.pasarguard or db.get_bind().dialect.name != "postgresql":
        return None
    samples = (await db.execute(text("""
        SELECT * FROM astra_admin_samples
        WHERE panel_id=:pid AND sampled_at > now()-interval '51 hours'
        ORDER BY sampled_at DESC
    """), {"pid": panel.id})).mappings().all()
    if not samples or not samples[0]["identity_key"].startswith(identity(panel)+":"):
        return None
    last = samples[0]
    points = []
    for row in samples:
        if row["identity_key"] != last["identity_key"]:
            break
        if points and (row["lifetime"] > points[-1]["lifetime"] or row["raw"] > points[-1]["raw"]):
            break
        points.append(row)

    def difference(a, b):
        remote = b["lifetime"] - a["lifetime"]
        raw = b["raw"] - a["raw"]
        return dict(start=a["sampled_at"], end=b["sampled_at"], remote=remote,
                    raw=raw, weighted=b["weighted"]-a["weighted"], gap=remote-raw)

    # Select observations near hour boundaries. Keep the actual time range.
    boundaries = {}
    for row in points:
        ts = row["sampled_at"].timestamp()
        boundary = round(ts / 3600) * 3600
        if abs(ts-boundary) <= 150:
            prev = boundaries.get(boundary)
            if prev is None or abs(ts-boundary) < abs(prev["sampled_at"].timestamp()-boundary):
                boundaries[boundary] = row
    intervals = {ts: difference(a, boundaries[ts+3600]) for ts, a in boundaries.items()
                 if ts+3600 in boundaries}
    windows = []
    for hours in (1, 24, 48):
        target = last["sampled_at"].timestamp() - hours*3600
        first = min(points, key=lambda x: abs(x["sampled_at"].timestamp()-target))
        if abs(first["sampled_at"].timestamp()-target) <= 150:
            windows.append(dict(hours=hours, **difference(first, last)))
    return dict(sampled_at=last["sampled_at"], remote=last["remote_bytes"],
                lifetime=last["lifetime"], users=last["remote_users"],
                stale=(datetime.now(timezone.utc)-last["sampled_at"]).total_seconds()>300,
                recent=difference(points[-1],last) if len(points)>1 else None,
                windows=windows, intervals=intervals)
