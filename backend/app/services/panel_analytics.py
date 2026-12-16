"""Collect and query per-panel analytics (raw usage, online, test quality)."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.panel import Panel
from app.models.panel_analytics import (
    PanelTestRun,
    PanelUsageHourBucket,
    PanelUsageState,
    PanelUserTrafficState,
)
from app.models.user import PanelAccount, PanelAccountStatus
from app.models.user_analytics import UserUsageState

logger = logging.getLogger("astra.panel_analytics")

# Any meaningful traffic growth between samples (~60s) marks the user online.
_ONLINE_MIN_BYTES = 4 * 1024
_IDLE_STREAK_END = 3
_HOUR_RETENTION_DAYS = 120
_TEST_RETENTION_DAYS = 180
_sample_lock = asyncio.Lock()
_refresh_lock = asyncio.Lock()

# "Really good" thresholds from ping-rank metrics
_GOOD_PING_MS = 180.0
_GOOD_STABILITY = 70.0
_GOOD_PACKET_LOSS = 5.0

_BRAND_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("iPhone", re.compile(r"iphone", re.I)),
    ("iPad", re.compile(r"ipad", re.I)),
    ("Samsung", re.compile(r"samsung|\bsm-[a-z0-9]+", re.I)),
    ("Xiaomi", re.compile(r"xiaomi|\bredmi\b|\bpoco\b|\bmi\s?\d", re.I)),
    ("Huawei", re.compile(r"huawei|\bhuawei|\balphabet", re.I)),
    ("Honor", re.compile(r"\bhonor\b|\bhry-", re.I)),
    ("OnePlus", re.compile(r"oneplus|\bop\d{2}", re.I)),
    ("OPPO", re.compile(r"\boppo\b|\bcph\d+", re.I)),
    ("vivo", re.compile(r"\bvivo\b", re.I)),
    ("Realme", re.compile(r"realme", re.I)),
    ("Nokia", re.compile(r"nokia", re.I)),
    ("Google Pixel", re.compile(r"pixel", re.I)),
    ("Sony", re.compile(r"sony|xperia", re.I)),
    ("LG", re.compile(r"\blg[- ]", re.I)),
    ("Motorola", re.compile(r"motorola|\bmoto\b", re.I)),
    ("Windows", re.compile(r"windows nt|windows phone", re.I)),
    ("macOS", re.compile(r"mac os x|macintosh", re.I)),
    ("Linux", re.compile(r"linux(?!.*android)", re.I)),
    ("Android", re.compile(r"android", re.I)),
]


def parse_device_brand(user_agent: str) -> str:
    ua = (user_agent or "").strip()
    if not ua:
        return "نامشخص"
    for name, pat in _BRAND_PATTERNS:
        if pat.search(ua):
            return name
    return "سایر"


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _hour_ts(dt: datetime | None = None) -> int:
    d = dt or _utc_now()
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    d = d.astimezone(timezone.utc)
    return int(d.replace(minute=0, second=0, microsecond=0).timestamp())


def _as_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _clamp_tz_offset(tz_offset_min: int | None) -> int:
    try:
        off = int(tz_offset_min or 0)
    except (TypeError, ValueError):
        off = 0
    return max(-14 * 60, min(14 * 60, off))


def _align_down_hour(ts: int) -> int:
    return int(ts) - (int(ts) % 3600)


def _align_up_hour(ts: int) -> int:
    t = int(ts)
    r = t % 3600
    return t if r == 0 else t + (3600 - r)


def _period_starts(now: datetime, tz_offset_min: int = 0) -> dict[str, int]:
    off = _clamp_tz_offset(tz_offset_min)
    local = now - timedelta(minutes=off)
    local_hour = local.replace(minute=0, second=0, microsecond=0)
    local_day = local.replace(hour=0, minute=0, second=0, microsecond=0)
    wd = local.weekday()
    local_week = (local - timedelta(days=wd)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    local_month = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if local_month.month == 12:
        next_month = local_month.replace(year=local_month.year + 1, month=1)
    else:
        next_month = local_month.replace(month=local_month.month + 1)
    prev_month = (local_month - timedelta(days=1)).replace(
        day=1, hour=0, minute=0, second=0, microsecond=0
    )

    def to_utc_ts(local_dt: datetime) -> int:
        return int((local_dt + timedelta(minutes=off)).timestamp())

    hour = to_utc_ts(local_hour)
    day = to_utc_ts(local_day)
    week = to_utc_ts(local_week)
    month = to_utc_ts(local_month)
    return {
        "hour": hour,
        "hour_end": hour + 3600,
        "day": day,
        "day_end": day + 86400,
        "week": week,
        "week_end": week + 7 * 86400,
        "month": month,
        "next_month": to_utc_ts(next_month),
        "prev_month": to_utc_ts(prev_month),
        "grid_hour": _align_down_hour(int(now.timestamp())),
        "tz_offset_min": off,
    }


def _hod_index(hour_ts: int, tz_offset_min: int = 0) -> int:
    off = _clamp_tz_offset(tz_offset_min)
    local_ts = int(hour_ts) - off * 60
    return int((local_ts % 86400) // 3600)


def _overlap_bytes(hour_ts: int, raw: int, start_ts: int, end_ts: int) -> int:
    if raw <= 0 or end_ts <= start_ts:
        return 0
    b0 = int(hour_ts)
    b1 = b0 + 3600
    o0 = max(b0, int(start_ts))
    o1 = min(b1, int(end_ts))
    if o1 <= o0:
        return 0
    if o0 == b0 and o1 == b1:
        return int(raw)
    return int(round(int(raw) * ((o1 - o0) / 3600.0)))


def _pending_bytes(*, live: int, cursor: int, seeded: bool) -> int:
    if not seeded:
        return 0
    return max(0, int(live) - int(cursor))


def _period_from_live_mark(
    live: int,
    *,
    mark_ts: int | None,
    mark_raw: int | None,
    period_ts: int,
    bucket: int = 0,
) -> tuple[int, int, int]:
    """Authoritative bytes in the current period from a live counter.

    ``bytes = live − mark_raw`` so the hour grows as soon as live grows —
    even before hour buckets are flushed. On rollover/reset, seed the mark
    so any already-flushed ``bucket`` is kept and lifetime is never dumped
    into «این ساعت» / «امروز».

    Returns (bytes_in_period, new_mark_ts, new_mark_raw).
    """
    live_i = max(0, int(live or 0))
    bucket_i = max(0, min(live_i, int(bucket or 0)))
    period_i = int(period_ts)
    prev_ts = int(mark_ts or 0)
    prev_raw = max(0, int(mark_raw or 0))
    if prev_ts != period_i or live_i < prev_raw:
        new_raw = max(0, live_i - bucket_i)
        return bucket_i, period_i, new_raw
    return max(0, live_i - prev_raw), period_i, prev_raw


def apply_live_period_marks(
    state: PanelUsageState,
    live: int,
    *,
    hour_ts: int,
    day_ts: int,
) -> tuple[int, int]:
    """Update hour/day watermarks on ``state``; return (hour_bytes, day_bytes)."""
    h, state.period_hour_ts, state.period_hour_raw = _period_from_live_mark(
        live,
        mark_ts=int(getattr(state, "period_hour_ts", 0) or 0),
        mark_raw=int(getattr(state, "period_hour_raw", 0) or 0),
        period_ts=hour_ts,
    )
    d, state.period_day_ts, state.period_day_raw = _period_from_live_mark(
        live,
        mark_ts=int(getattr(state, "period_day_ts", 0) or 0),
        mark_raw=int(getattr(state, "period_day_raw", 0) or 0),
        period_ts=day_ts,
    )
    # Day must include this hour; never show day < hour
    if d < h:
        d = h
    return int(h), int(d)


def format_bps(bps: float) -> str:
    n = float(bps or 0)
    if n <= 0:
        return "۰"
    mbytes_s = n / 8.0 / (1024 * 1024)
    if mbytes_s >= 1:
        return f"{mbytes_s:.2f} MB/s"
    kbytes_s = n / 8.0 / 1024
    if kbytes_s >= 1:
        return f"{kbytes_s:.1f} KB/s"
    return f"{n / 8.0:.0f} B/s"


def _pct_change(cur: int | float, prev: int | float) -> float | None:
    p = float(prev or 0)
    c = float(cur or 0)
    if p <= 0:
        return None if c <= 0 else 100.0
    return round(((c - p) / p) * 100.0, 1)


async def _get_or_create_panel_state(db: AsyncSession, panel_id: int) -> PanelUsageState:
    st = await db.get(PanelUsageState, int(panel_id))
    if st is None:
        st = PanelUsageState(panel_id=int(panel_id), last_raw_total=0)
        db.add(st)
        await db.flush()
    return st


async def _bump_panel_hour(
    db: AsyncSession,
    panel_id: int,
    hour_ts: int,
    delta: int,
    active_seconds: int,
    peak_bps: float,
    online_n: int,
) -> None:
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy import text
        await db.execute(text("""
            UPDATE panel_usage_hour_buckets SET active_seconds=least(3600,active_seconds+:seconds),
                peak_bps=greatest(peak_bps,:peak), sample_count=sample_count+1,
                online_peak=greatest(online_peak,:online), online_sum=online_sum+:online
            WHERE panel_id=:pid AND hour_ts=:hour
        """), dict(seconds=active_seconds, peak=peak_bps, online=online_n, pid=panel_id, hour=hour_ts))
        return
    row = (
        await db.execute(
            select(PanelUsageHourBucket).where(
                PanelUsageHourBucket.panel_id == int(panel_id),
                PanelUsageHourBucket.hour_ts == int(hour_ts),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        db.add(
            PanelUsageHourBucket(
                panel_id=int(panel_id),
                hour_ts=int(hour_ts),
                raw_bytes=max(0, int(delta)),
                active_seconds=max(0, int(active_seconds)),
                sample_count=1,
                peak_bps=max(0.0, float(peak_bps)),
                online_sum=max(0, int(online_n)),
                online_peak=max(0, int(online_n)),
            )
        )
        return
    row.raw_bytes = int(row.raw_bytes or 0) + max(0, int(delta))
    row.active_seconds = int(row.active_seconds or 0) + max(0, int(active_seconds))
    row.sample_count = int(row.sample_count or 0) + 1
    row.online_sum = int(row.online_sum or 0) + max(0, int(online_n))
    if int(online_n) > int(row.online_peak or 0):
        row.online_peak = int(online_n)
    if float(peak_bps) > float(row.peak_bps or 0):
        row.peak_bps = float(peak_bps)


async def _distribute_panel_delta(
    db: AsyncSession,
    panel_id: int,
    delta: int,
    start: datetime,
    end: datetime,
    *,
    peak_bps: float = 0.0,
    online_n: int = 0,
    active: bool = False,
) -> None:
    if delta <= 0:
        return
    start = _as_utc(start) or end
    end = _as_utc(end) or start
    # Multi-hour idle gap → credit ONLY the current hour. Spreading invents
    # flat fake bars across empty past hours (seen after a 2-day sampler stall).
    gap_sec = max(0.0, (end - start).total_seconds())
    if end <= start or gap_sec > 2 * 3600:
        await _bump_panel_hour(
            db, panel_id, _hour_ts(end), delta, 0, peak_bps, int(online_n)
        )
        return
    total_sec = gap_sec
    segs: list[tuple[int, float]] = []
    t = start
    while t < end:
        hour_floor = _hour_ts(t)
        hour_end = datetime.fromtimestamp(hour_floor + 3600, tz=timezone.utc)
        seg_end = min(end, hour_end)
        segs.append((hour_floor, max(0.0, (seg_end - t).total_seconds())))
        t = seg_end
    if not segs:
        await _bump_panel_hour(
            db, panel_id, _hour_ts(end), delta, 0, peak_bps, int(online_n)
        )
        return
    assigned = 0
    for i, (h, sec) in enumerate(segs):
        if i == len(segs) - 1:
            part = max(0, delta - assigned)
        else:
            part = int(round(delta * (sec / total_sec))) if total_sec > 0 else 0
            assigned += part
        act = int(round(sec)) if active else 0
        if part > 0 or act > 0:
            await _bump_panel_hour(
                db, panel_id, h, part, act, peak_bps, int(online_n)
            )


async def apply_panel_raw_sample(
    db: AsyncSession,
    panel_id: int,
    raw_total: int,
    *,
    online_n: int = 0,
    now: datetime | None = None,
) -> None:
    now = _as_utc(now) or _utc_now()
    state = await _get_or_create_panel_state(db, panel_id)
    prev = int(state.last_raw_total or 0)
    raw = max(0, int(raw_total))
    last_at = _as_utc(state.last_sample_at)
    if last_at is None:
        state.last_raw_total = raw
        state.last_sample_at = now
        return

    dt = max(1.0, (now - last_at).total_seconds())
    dt_rate = max(1.0, min(600.0, dt))
    delta = 0 if raw < prev else (raw - prev)
    # Cap natural growth vs a short window even after long stalls — a 2-day
    # gap used to make max_natural enormous and paint flat fake 24h bars.
    rate_window = min(dt, 2 * 3600.0)
    max_natural = max(30 * 1024 * 1024, int(rate_window * (500_000_000 / 8)))
    chart_h = _hour_ts(now)
    # Iran admin UI (UTC+3:30 → JS offset -210). Day marks must use this,
    # not UTC midnight, or «امروز» resets to «این ساعت» on every page load.
    day_ts = int(_period_starts(now, -210)["day"])
    # Long stall / absurd jump: adopt the new baseline. Do NOT paint the gap
    # into the current hour (that made one 1TB bar and zeroed every other hour).
    if delta > max_natural or dt > 2 * 3600:
        gap = delta
        state.last_raw_total = raw
        state.last_sample_at = now
        state.period_hour_ts = chart_h
        state.period_hour_raw = raw
        if int(getattr(state, "period_day_ts", 0) or 0) == day_ts:
            state.period_day_raw = int(getattr(state, "period_day_raw", 0) or 0) + gap
        else:
            state.period_day_ts = day_ts
            state.period_day_raw = raw
        return
    # Long stall: credit catch-up into the *current* hour only (no past fill).
    dist_start = last_at if dt <= 2 * 3600 else now
    rate_bps = (delta * 8.0) / dt_rate if delta > 0 else 0.0
    active = delta >= _ONLINE_MIN_BYTES
    await _distribute_panel_delta(
        db,
        panel_id,
        delta,
        dist_start,
        now,
        peak_bps=rate_bps,
        online_n=int(online_n),
        active=active,
    )
    if rate_bps > float(state.peak_bps or 0):
        state.peak_bps = float(rate_bps)
        state.peak_bps_at = now
    state.last_raw_total = raw
    state.last_sample_at = now
    # Keep chart-hour watermark aligned with the sample cursor so overview
    # never re-seeds mid-hour to the full lifetime total.
    if int(getattr(state, "period_hour_ts", 0) or 0) != chart_h:
        state.period_hour_ts = chart_h
        state.period_hour_raw = raw - delta if delta > 0 else raw
    elif delta > 0:
        # mark stays; implied hour bytes grow with live
        pass
    if int(getattr(state, "period_day_ts", 0) or 0) != day_ts:
        state.period_day_ts = day_ts
        state.period_day_raw = raw - delta if delta > 0 else raw


async def apply_panel_user_sample(
    db: AsyncSession,
    user_id: int,
    panel_id: int,
    raw: int,
    *,
    now: datetime | None = None,
) -> bool:
    """Update (user,panel) cursor; return True if currently online on this panel."""
    now = _as_utc(now) or _utc_now()
    row = (
        await db.execute(
            select(PanelUserTrafficState).where(
                PanelUserTrafficState.user_id == int(user_id),
                PanelUserTrafficState.panel_id == int(panel_id),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        db.add(
            PanelUserTrafficState(
                user_id=int(user_id),
                panel_id=int(panel_id),
                last_raw=max(0, int(raw)),
                last_sample_at=now,
                online_since=None,
                idle_streak=0,
            )
        )
        return False

    prev = int(row.last_raw or 0)
    cur = max(0, int(raw))
    last_at = _as_utc(row.last_sample_at)
    if last_at is None:
        row.last_raw = cur
        row.last_sample_at = now
        return False

    delta = 0 if cur < prev else (cur - prev)
    if delta >= _ONLINE_MIN_BYTES:
        if row.online_since is None:
            row.online_since = now
        row.idle_streak = 0
    else:
        if row.online_since is not None:
            row.idle_streak = int(row.idle_streak or 0) + 1
            if row.idle_streak >= _IDLE_STREAK_END:
                row.online_since = None
                row.idle_streak = 0
    row.last_raw = cur
    row.last_sample_at = now
    return row.online_since is not None


async def _sample_panels_with_db(db: AsyncSession, *, now: datetime | None = None) -> dict[str, int]:
    """Advance panel hour cursors from Σ PanelAccount — panel-level only.

    Per-(user,panel) online sampling over 100k+ rows previously took ~40 minutes
    and starved live refresh / the whole API. Hour stats only need panel totals.
    """
    now = _as_utc(now) or _utc_now()
    panel_rows = (
        await db.execute(
            select(
                PanelAccount.panel_id,
                func.coalesce(func.sum(PanelAccount.used_traffic), 0),
            )
            .where(
                PanelAccount.status.in_(
                    (
                        PanelAccountStatus.active,
                        PanelAccountStatus.error,
                        PanelAccountStatus.deleted,
                    )
                )
            )
            .group_by(PanelAccount.panel_id)
        )
    ).all()

    raw_by_panel: dict[int, int] = {
        int(pid): int(total or 0) for pid, total in panel_rows
    }
    all_pids = {int(r[0]) for r in (await db.execute(select(Panel.id))).all()}
    for pid in all_pids:
        raw_by_panel.setdefault(int(pid), 0)

    n_p = 0
    for pid, raw in raw_by_panel.items():
        try:
            async with db.begin_nested():
                await apply_panel_raw_sample(
                    db,
                    int(pid),
                    int(raw),
                    online_n=0,
                    now=now,
                )
            n_p += 1
        except Exception:  # noqa: BLE001
            logger.exception("panel sample p=%s failed", pid)
    await db.commit()
    return {"panels": n_p, "user_panel": 0}


async def sample_all_panels_once(*, force: bool = False) -> dict[str, int]:
    """Sample raw traffic per panel + per (user,panel) online flags.

    Never blocks waiting on the lock — a busy sampler returns skipped so HTTP
    / live-refresh cannot deadlock the event loop.
    """
    from app.core.database import AsyncSessionLocal

    _ = force
    if _sample_lock.locked():
        return {"skipped": 1, "busy": 1}
    async with _sample_lock:
        t0 = time.monotonic()
        async with AsyncSessionLocal() as db:
            stats = await _sample_panels_with_db(db)
        stats["ms"] = int((time.monotonic() - t0) * 1000)
        return stats


def _coeff_from_panel_config(config: dict | None) -> float:
    """Local coeff reader — avoid importing heavy orchestrator on every overview."""
    from app.services.quota import norm_coeff

    try:
        return float(norm_coeff((config or {}).get("coefficient", 1)))
    except Exception:  # noqa: BLE001
        return 1.0


async def _astra_client_raw_by_panel(db: AsyncSession) -> dict[int, int]:
    """Σ (used_down+used_up) from AstraNodeClient — source of truth for Astra."""
    from app.models.astra_outbound import AstraNodeClient

    rows = (
        await db.execute(
            select(
                AstraNodeClient.panel_id,
                AstraNodeClient.used_down,
                AstraNodeClient.used_up,
            )
        )
    ).all()
    out: dict[int, int] = {}
    for pid, down, up in rows:
        pid_i = int(pid)
        out[pid_i] = out.get(pid_i, 0) + max(0, int(down or 0)) + max(0, int(up or 0))
    return out


async def live_panel_raw_and_weighted(
    db: AsyncSession, *, only_panel: int | None = None,
) -> dict[int, dict[str, int]]:
    """Σ raw and Σ (raw × coefficient) per panel — SQL-aggregated (fast).

    Fetching 180k+ PanelAccount rows in Python timed out live refresh and
    returned empty totals. Group-by collapses to a few hundred rows.
    """
    from app.models.group import GroupPanel
    from app.services.quota import norm_coeff, weighted_bytes

    gp_rows = (
        await db.execute(
            select(GroupPanel.panel_id, GroupPanel.group_id, GroupPanel.config)
        )
    ).all()
    claim: dict[tuple[int, int], float] = {}
    panel_max: dict[int, float] = {}
    for pid, gid, cfg in gp_rows:
        c = _coeff_from_panel_config(cfg if isinstance(cfg, dict) else {})
        claim[(int(pid), int(gid))] = c
        panel_max[int(pid)] = max(float(panel_max.get(int(pid), 0.0)), c)

    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy import text
        # A remote can belong to several groups. Pick the largest meter
        # once, and apply the coefficient only to bytes after its anchor.
        totals = await db.execute(text("""
            WITH meters AS (
                SELECT DISTINCT ON (panel_id,user_id,identity_key)
                    panel_id,user_id,identity_key,used_traffic,coeff_anchor_weighted,
                    coeff_anchor_raw,applied_coefficient
                FROM (
                    SELECT panel_id,user_id,id,used_traffic,coeff_anchor_weighted,
                           coeff_anchor_raw,applied_coefficient,status,
                           coalesce(nullif(lower(trim(remote_username)),''),remote_id,
                                    '#' || id::text) AS identity_key
                    FROM panel_accounts WHERE used_traffic > 0
                     AND (CAST(:only_panel AS integer) IS NULL OR panel_id=:only_panel)
                ) a
                ORDER BY panel_id,user_id,identity_key,used_traffic DESC,
                         (status='deleted'),id
            )
            SELECT panel_id,sum(used_traffic),
                   sum(coalesce(coeff_anchor_weighted,0) +
                       round(greatest(0,used_traffic-coalesce(coeff_anchor_raw,0))
                             *coalesce(applied_coefficient,1))::bigint)
            FROM meters GROUP BY panel_id
        """), {"only_panel": only_panel})
        out = {int(pid): {"raw": int(raw), "weighted": int(weighted)}
               for pid, raw, weighted in totals}
    else:
        rows = (
            await db.execute(
                select(
                    PanelAccount.panel_id,
                    PanelAccount.group_id,
                    PanelAccount.applied_coefficient,
                    func.coalesce(func.sum(PanelAccount.used_traffic), 0),
                )
                .where(
                    PanelAccount.status.in_(
                        (
                            PanelAccountStatus.active,
                            PanelAccountStatus.error,
                            PanelAccountStatus.deleted,
                        )
                    )
                )
                .group_by(
                    PanelAccount.panel_id,
                    PanelAccount.group_id,
                    PanelAccount.applied_coefficient,
                )
            )
        ).all()

        out: dict[int, dict[str, int]] = {}
        for pid, gid, applied, raw in rows:
            pid_i = int(pid)
            raw_i = max(0, int(raw or 0))
            if applied is not None:
                coeff = norm_coeff(applied)
            elif gid is not None:
                coeff = claim.get((pid_i, int(gid)), panel_max.get(pid_i, 1.0) or 1.0)
            else:
                coeff = panel_max.get(pid_i, 1.0) or 1.0
            slot = out.setdefault(pid_i, {"raw": 0, "weighted": 0})
            slot["raw"] += raw_i
            slot["weighted"] += int(weighted_bytes(raw_i, coeff))

    # Astra clients fill ONLY when a panel has no account rows yet.
    # Never prefer client Σ over accounts — sampler/marks use account Σ, and a
    # higher client total would dump the historical gap into «این ساعت».
    try:
        client_raw = await _astra_client_raw_by_panel(db)
    except Exception:  # noqa: BLE001
        logger.debug("astra client raw overlay failed", exc_info=True)
        client_raw = {}
    for pid, craw in client_raw.items():
        pid_i = int(pid)
        craw_i = max(0, int(craw or 0))
        slot = out.setdefault(pid_i, {"raw": 0, "weighted": 0})
        if int(slot["raw"] or 0) > 0 or craw_i <= 0:
            continue
        coeff = panel_max.get(pid_i, 1.0) or 1.0
        slot["raw"] = craw_i
        slot["weighted"] = int(weighted_bytes(craw_i, coeff))
    return out


async def ensure_panel_cursors_seeded(
    db: AsyncSession,
    live_totals: dict[int, int],
    *,
    now: datetime | None = None,
) -> int:
    """Seed panel cursors at current live WITHOUT dumping lifetime into hours.

    Must run *before* Xray sync so the post-sync growth is flushed into the
    current chart hour instead of being absorbed into a first-seed baseline.
    """
    now = _as_utc(now) or _utc_now()
    n = 0
    for pid, live in live_totals.items():
        try:
            async with db.begin_nested():
                state = await _get_or_create_panel_state(db, int(pid))
                if state.last_sample_at is not None:
                    continue
                state.last_raw_total = max(0, int(live or 0))
                state.last_sample_at = now
                n += 1
        except Exception:  # noqa: BLE001
            logger.debug("seed panel cursor p=%s failed", pid, exc_info=True)
    if n:
        try:
            await db.commit()
        except Exception:  # noqa: BLE001
            logger.debug("seed panel cursors commit failed", exc_info=True)
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
    return n


async def dashboard_weighted_total(db: AsyncSession) -> int:
    """Same number as dashboard «ترافیک مصرفی» — effective capped usage."""
    from sqlalchemy import case as sa_case

    from app.models.user import User

    return int(
        (
            await db.execute(
                select(
                    func.coalesce(
                        func.sum(
                            sa_case(
                                (
                                    (func.coalesce(User.data_limit, 0) > 0)
                                    & (
                                        func.coalesce(User.used_traffic, 0)
                                        > User.data_limit
                                    ),
                                    User.data_limit,
                                ),
                                else_=func.coalesce(User.used_traffic, 0),
                            )
                        ),
                        0,
                    )
                )
            )
        ).scalar()
        or 0
    )


async def live_panel_totals(db: AsyncSession) -> dict[int, int]:
    """Current Σ PanelAccount.used_traffic per panel (authoritative cumulative)."""
    usage = await live_panel_raw_and_weighted(db)
    return {pid: int(v["raw"]) for pid, v in usage.items()}


async def sync_astra_panels_live(
    db: AsyncSession | None = None,
    *,
    timeout_per_panel: float = 2.0,
    rebuild_on_limit: bool = False,
) -> int:
    """Pull fresh Xray traffic into PanelAccount for all active Astra panels.

    Fully isolated from the caller session (avoids PendingRollbackError after a
    failed seed/query). Each panel uses its own session in parallel.
    """
    from app.core.database import AsyncSessionLocal
    from app.models.panel import PanelType
    from app.services import astra_node as astra_node_svc

    async with AsyncSessionLocal() as list_db:
        panel_ids = [
            int(pid)
            for (pid,) in (
                await list_db.execute(
                    select(Panel.id).where(
                        Panel.type == PanelType.astra,
                        Panel.is_active.is_(True),
                    )
                )
            ).all()
        ]
    if not panel_ids:
        return 0

    async def _one(pid: int) -> int:
        try:
            async with AsyncSessionLocal() as s:
                panel = await s.get(Panel, pid)
                if panel is None:
                    return 0
                n = int(
                    await astra_node_svc.sync_traffic_from_xray(
                        s,
                        panel,
                        timeout=timeout_per_panel,
                        rebuild_on_limit=rebuild_on_limit,
                    )
                    or 0
                )
                try:
                    await s.commit()
                except Exception:  # noqa: BLE001
                    await s.rollback()
                    return 0
                return n
        except Exception:  # noqa: BLE001
            logger.debug(
                "astra analytics sync panel=%s failed", pid, exc_info=True
            )
            return 0

    results = await asyncio.gather(*[_one(pid) for pid in panel_ids])
    updated = int(sum(int(x or 0) for x in results))
    if db is not None:
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass
        try:
            db.expire_all()
        except Exception:  # noqa: BLE001
            pass
    return updated


async def flush_live_deltas_to_hours(
    db: AsyncSession,
    live_totals: dict[int, int],
    *,
    now: datetime | None = None,
) -> int:
    """Write unflushed live growth into the *current* hour bucket.

    Unlike the background sampler, catch-up after Xray sync is credited entirely
    to the current hour — spreading a multi-hour idle gap would invent fake
    traffic in empty past hours and under-count the active hour.

    Source-switch jumps (e.g. account Σ → Astra client Σ) are adopted as a new
    baseline and never written into the chart hour.
    """
    now = _as_utc(now) or _utc_now()
    hour_ts = _hour_ts(now)
    touched = 0
    for pid, live in live_totals.items():
        try:
            async with db.begin_nested():
                state = await _get_or_create_panel_state(db, int(pid))
                raw = max(0, int(live))
                prev = int(state.last_raw_total or 0)
                last_at = _as_utc(state.last_sample_at)
                if last_at is None:
                    # First seed: adopt baseline, do not dump lifetime into chart
                    state.last_raw_total = raw
                    state.last_sample_at = now
                    touched += 1
                    continue
                delta = 0 if raw < prev else (raw - prev)
                dt = max(1.0, (now - last_at).total_seconds())
                # Same rule as the sampler: a multi-hour gap is a new baseline,
                # never one chart bar.
                if dt > 2 * 3600 and delta > 0:
                    state.last_raw_total = raw
                    state.last_sample_at = now
                    state.period_hour_ts = hour_ts
                    state.period_hour_raw = raw
                    touched += 1
                    continue
                mark_h = int(getattr(state, "period_hour_raw", 0) or 0)
                mark_h_ts = int(getattr(state, "period_hour_ts", 0) or 0)
                # Cursor still on an older scale (e.g. accounts) while live/mark
                # already on client Σ → rebase cursor only, never credit the gap.
                if (
                    delta > 1_000_000
                    and mark_h_ts == hour_ts
                    and mark_h >= prev
                    and raw >= mark_h
                    and (raw - mark_h) < delta
                ):
                    state.last_raw_total = raw
                    state.last_sample_at = now
                    touched += 1
                    continue
                # Absurd jump vs elapsed time → live-source rebase, not traffic.
                max_natural = max(30 * 1024 * 1024, int(dt * (500_000_000 / 8)))
                if delta > max_natural:
                    gap = delta
                    state.last_raw_total = raw
                    state.last_sample_at = now
                    if mark_h_ts == hour_ts:
                        state.period_hour_raw = mark_h + gap
                    if int(getattr(state, "period_day_ts", 0) or 0):
                        state.period_day_raw = int(
                            getattr(state, "period_day_raw", 0) or 0
                        ) + gap
                    touched += 1
                    continue
                if delta > 0:
                    await _bump_panel_hour(
                        db,
                        int(pid),
                        hour_ts,
                        delta,
                        active_seconds=0,
                        peak_bps=0.0,
                        online_n=0,
                    )
                state.last_raw_total = raw
                state.last_sample_at = now
                touched += 1
        except Exception:  # noqa: BLE001
            logger.debug("flush live hour p=%s failed", pid, exc_info=True)
    if touched:
        try:
            await db.commit()
        except Exception:  # noqa: BLE001
            logger.debug("flush live hour commit failed", exc_info=True)
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
    return touched


def _scale_weighted(raw_part: int, raw_total: int, weighted_total: int) -> int:
    """Map a raw period slice to weighted using the panel's live raw→weighted ratio."""
    r = max(0, int(raw_part or 0))
    rt = max(0, int(raw_total or 0))
    wt = max(0, int(weighted_total or 0))
    if r <= 0 or rt <= 0:
        return 0
    return int(round(r * (wt / rt)))


def _period_bytes_from_panel(
    *,
    live: int,
    pending: int,
    bucket: int,
    watermark: int,
) -> int:
    """Hour/day from our sampled buckets (+safe pending), floored by live watermark.

    Pending larger than a short sampling lag is ignored so a stale cursor cannot
    dump lifetime bytes into «امروز» / «این ساعت».
    """
    live_i = max(0, int(live or 0))
    if live_i <= 0:
        return 0
    bucket_i = max(0, int(bucket or 0))
    pending_i = max(0, int(pending or 0))
    # ~1–few minutes of lag, or 5% of live — never a multi-day backlog
    pending_cap = max(
        64 * 1024 * 1024,
        bucket_i * 3,
        int(live_i * 0.05),
    )
    safe_pending = min(pending_i, pending_cap)
    from_buckets = min(bucket_i + safe_pending, live_i)
    from_wm = min(max(0, int(watermark or 0)), live_i)
    return max(from_buckets, from_wm)


async def refresh_panels_live(
    *,
    pull_remotes: bool = False,
    astra_only: bool = True,
) -> dict[str, Any]:
    """Refresh panel analytics sources.

    Default is Astra-only (local Xray statsquery) — fast and accurate for the
    panel stats page. Remote Marzban/etc pulls are opt-in and can take minutes.
    """
    from app.core.database import AsyncSessionLocal
    from app.models.user import User
    from app.services.orchestrator import refresh_users_usage_batch

    t0 = time.monotonic()
    pulled = 0
    astra_synced = 0

    async with AsyncSessionLocal() as db:
        # 1) Fast path: Astra node local stats (always)
        try:
            astra_synced = await sync_astra_panels_live(
                db, timeout_per_panel=1.2, rebuild_on_limit=False
            )
        except Exception:  # noqa: BLE001
            logger.warning("astra bulk sync for analytics failed", exc_info=True)

        # 2) Optional remote pull (slow) — disabled by default
        if pull_remotes and not astra_only:
            try:
                users = list(
                    (
                        await db.execute(
                            select(User)
                            .join(PanelAccount, PanelAccount.user_id == User.id)
                            .distinct()
                            .order_by(User.id.desc())
                            .limit(80)
                        )
                    )
                    .scalars()
                    .unique()
                    .all()
                )
                if users:
                    await asyncio.wait_for(
                        refresh_users_usage_batch(
                            db,
                            users,
                            force=True,
                            concurrency=8,
                            push_remotes=False,
                            quick=True,
                            isolated=False,
                        ),
                        timeout=12.0,
                    )
                    await db.commit()
                    pulled = len(users)
            except Exception:  # noqa: BLE001
                logger.warning("panel analytics remote pull failed", exc_info=True)
                try:
                    await db.rollback()
                except Exception:  # noqa: BLE001
                    pass

    sample_stats = await sample_all_panels_once(force=True)
    return {
        "ok": True,
        "users_pulled": pulled,
        "astra_synced": astra_synced,
        "astra_only": bool(astra_only or not pull_remotes),
        **sample_stats,
        "ms": int((time.monotonic() - t0) * 1000),
    }


def _empty_panel_overview(*, tz_offset_min: int = 0) -> dict[str, Any]:
    """Minimal valid overview payload so the UI never breaks on refresh errors."""
    now = _utc_now()
    periods = _period_starts(now, tz_offset_min)
    grid_hour = int(periods["grid_hour"])
    g_start = grid_hour - 23 * 3600
    return {
        "generated_at": now.isoformat(),
        "tz_offset_min": int(periods["tz_offset_min"]),
        "show_online": False,
        "online": {
            "available": False,
            "source": "none",
            "total_online": 0,
            "panel_online_total": 0,
            "by_panel": [],
            "operators": {},
            "brands": {},
        },
        "totals": {
            "raw_current": 0,
            "weighted_current": 0,
            "account_weighted": 0,
            "raw_pending": 0,
            "raw_hour": 0,
            "weighted_hour": 0,
            "raw_day": 0,
            "weighted_day": 0,
            "panels": 0,
        },
        "top": {"by_current": None, "by_hour": None, "by_day": None},
        "top_day_panels": [],
        "global_hourly": [
            {
                "hour_ts": g_start + i * 3600,
                "raw_bytes": 0,
                "weighted_bytes": 0,
                "is_current": (g_start + i * 3600) == grid_hour,
            }
            for i in range(24)
        ],
        "hour_of_day": {"bytes": [0] * 24, "peak_hour": None, "peak_bytes": 0},
        "panels": [],
        "chart_hour_ts": grid_hour,
        "chart_hour_end_ts": grid_hour + 3600,
        "note": "آمار موقتاً در دسترس نبود — دوباره تازه‌سازی کنید.",
    }


async def _quick_overview(
    *,
    tz_offset_min: int,
    persist: bool,
    timeout: float,
) -> dict[str, Any]:
    from app.core.database import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        return await asyncio.wait_for(
            build_panel_overview(
                db,
                tz_offset_min=tz_offset_min,
                sync_astra=False,
                persist=persist,
            ),
            timeout=max(0.8, float(timeout)),
        )


async def refresh_panel_analytics_fast(
    *,
    tz_offset_min: int = 0,
    budget_s: float = 5.5,
) -> dict[str, Any]:
    """«تازه‌سازی زنده» — hard-capped. Always returns an overview."""
    from app.core.database import AsyncSessionLocal

    t0 = time.monotonic()
    budget = min(16.0, max(4.0, float(budget_s or 5.5)))
    astra_synced = 0
    users_pulled = 0
    bytes_hint = 0
    err: str | None = None

    # Another refresh already running — return a fast read so the UI never waits
    if _refresh_lock.locked():
        try:
            overview = await _quick_overview(
                tz_offset_min=tz_offset_min, persist=False, timeout=2.5
            )
        except Exception:  # noqa: BLE001
            overview = _empty_panel_overview(tz_offset_min=tz_offset_min)
        return {
            "ok": True,
            "stats": {
                "astra_synced": 0,
                "astra_only": True,
                "users_pulled": 0,
                "bytes_added": 0,
                "ms": int((time.monotonic() - t0) * 1000),
                "busy": 1,
            },
            "overview": overview,
        }

    async with _refresh_lock:
        pre_live: dict[int, int] = {}
        # Each phase uses a fresh session so one failure cannot PendingRollback
        # the rest of the refresh (root cause of astra_synced=0 forever).
        try:
            async with AsyncSessionLocal() as db:
                try:
                    pre = await asyncio.wait_for(
                        live_panel_raw_and_weighted(db), timeout=1.2
                    )
                    pre_live = {pid: int(v["raw"]) for pid, v in pre.items()}
                    await ensure_panel_cursors_seeded(
                        db, pre_live, now=_utc_now()
                    )
                except Exception:  # noqa: BLE001
                    logger.debug("fast refresh pre-seed failed", exc_info=True)
                    try:
                        await db.rollback()
                    except Exception:  # noqa: BLE001
                        pass
        except Exception as exc:  # noqa: BLE001
            err = f"pre:{type(exc).__name__}"

        sync_budget = min(2.8, max(1.5, budget * 0.45))
        try:
            astra_synced = int(
                await asyncio.wait_for(
                    sync_astra_panels_live(
                        None,
                        timeout_per_panel=1.2,
                        rebuild_on_limit=False,
                    ),
                    timeout=sync_budget,
                )
                or 0
            )
        except Exception as exc:  # noqa: BLE001
            err = err or f"sync:{type(exc).__name__}"
            logger.debug("fast refresh astra sync failed", exc_info=True)

        # Sample Σ used_traffic for ALL panels (DB) into the current hour.
        # Remote pulls stay in the background loop — they timeout inside the
        # short live-refresh budget and must not block «این ساعت».
        try:
            await asyncio.wait_for(
                sample_all_panels_once(force=True), timeout=2.5
            )
        except Exception as exc:  # noqa: BLE001
            err = err or f"sample:{type(exc).__name__}"
            logger.debug("fast refresh panel sample failed", exc_info=True)

        # Fresh /api/system online counts for both analytics pages
        try:
            async with AsyncSessionLocal() as db:
                await asyncio.wait_for(
                    refresh_panel_system_stats(
                        db, force=True, max_age_sec=0, overall_timeout=8.0
                    ),
                    timeout=9.0,
                )
        except Exception as exc:  # noqa: BLE001
            err = err or f"sys:{type(exc).__name__}"
            logger.debug("fast refresh system online failed", exc_info=True)

        try:
            async with AsyncSessionLocal() as db:
                try:
                    post = await asyncio.wait_for(
                        live_panel_raw_and_weighted(db), timeout=1.2
                    )
                    post_live = {pid: int(v["raw"]) for pid, v in post.items()}
                    bytes_hint = sum(
                        max(
                            0,
                            int(post_live.get(pid, 0)) - int(pre_live.get(pid, 0)),
                        )
                        for pid in set(pre_live) | set(post_live)
                    )
                    await asyncio.wait_for(
                        flush_live_deltas_to_hours(
                            db, post_live, now=_utc_now()
                        ),
                        timeout=2.0,
                    )
                except Exception as exc:  # noqa: BLE001
                    err = err or f"flush:{type(exc).__name__}"
                    logger.debug("fast refresh flush failed", exc_info=True)
                    try:
                        await db.rollback()
                    except Exception:  # noqa: BLE001
                        pass
        except Exception as exc:  # noqa: BLE001
            err = err or f"phase1:{type(exc).__name__}"
            logger.exception("fast refresh phase1 failed")

        overview: dict[str, Any] | None = None
        remain = max(1.2, budget - (time.monotonic() - t0))
        try:
            # Persist marks so next GET shows the new hour — keep it short
            overview = await _quick_overview(
                tz_offset_min=tz_offset_min,
                persist=True,
                timeout=remain,
            )
        except Exception as exc:  # noqa: BLE001
            err = err or f"overview:{type(exc).__name__}"
            logger.debug("fast refresh overview persist failed", exc_info=True)
            try:
                overview = await _quick_overview(
                    tz_offset_min=tz_offset_min,
                    persist=False,
                    timeout=2.0,
                )
            except Exception:  # noqa: BLE001
                overview = _empty_panel_overview(tz_offset_min=tz_offset_min)

        return {
            "ok": True,
            "stats": {
                "astra_synced": astra_synced,
                "astra_only": False,
                "users_pulled": int(users_pulled),
                "bytes_added": int(bytes_hint),
                "ms": int((time.monotonic() - t0) * 1000),
                "error": err,
            },
            "overview": overview or _empty_panel_overview(tz_offset_min=tz_offset_min),
        }


async def build_global_hourly_24h(
    db: AsyncSession,
    *,
    tz_offset_min: int = 0,
) -> dict[str, Any]:
    """Rolling 24h series from ``panel_usage_hour_buckets`` (live panel source).

    Used by the Users analytics overview so the page stays full even when
    per-user ``usage_hour_buckets`` lag behind.
    """
    now = _utc_now()
    periods = _period_starts(now, tz_offset_min)
    grid_hour = int(periods["grid_hour"])
    day = int(periods["day"])
    day_end = int(periods["day_end"])
    hour = int(periods["hour"])
    hour_end = int(periods["hour_end"])
    g_start = grid_hour - 23 * 3600

    rows = (
        await db.execute(
            select(
                PanelUsageHourBucket.hour_ts,
                func.coalesce(
                    func.sum(PanelUsageHourBucket.raw_bytes),
                    0,
                ),
            )
            .where(
                PanelUsageHourBucket.hour_ts >= min(g_start, day) - 3600,
                PanelUsageHourBucket.hour_ts <= grid_hour,
            )
            .group_by(PanelUsageHourBucket.hour_ts)
        )
    ).all()
    by_ts = {int(ts): int(raw or 0) for ts, raw in rows}
    weights, coverage = await _recorded_weights(db, g_start)
    weighted = {}
    for (_, ts), size in weights.items():
        weighted[ts] = weighted.get(ts, 0) + size

    global_hourly: list[dict[str, Any]] = []
    for i in range(24):
        ts = g_start + i * 3600
        raw = int(by_ts.get(ts, 0))
        global_hourly.append(
            {
                "hour_ts": ts,
                "raw_bytes": raw,
                "observed": ts in by_ts or ts in coverage,
                "weighted_bytes": weighted.get(ts, raw),
                "is_current": ts == grid_hour,
            }
        )
    raw_24h = sum(int(h["raw_bytes"]) for h in global_hourly)
    raw_hour = sum(
        _overlap_bytes(ts, raw, hour, hour_end) for ts, raw in by_ts.items()
    )
    raw_day = sum(
        _overlap_bytes(ts, raw, day, day_end) for ts, raw in by_ts.items()
    )
    return {
        "global_hourly": global_hourly,
        "raw_24h": int(raw_24h),
        "weighted_24h": sum(h["weighted_bytes"] for h in global_hourly),
        "raw_hour": int(raw_hour),
        "raw_day": int(raw_day),
        "source": "panel_usage_hour_buckets",
    }


async def fleet_period_bytes(
    db: AsyncSession,
    ranges: dict[str, tuple[int, int]],
    *,
    live_hour_ts: int = 0,
    live_hour_bytes: int = 0,
) -> dict[str, int]:
    """Sum panel hour buckets per window, dropping poison hours.

    The current hour cell is replaced by the live watermark so a catch-up dump
    cannot dominate «امروز» / the 24h chart.
    """
    if not ranges:
        return {}
    lo = min(int(a) for a, _b in ranges.values())
    hi = max(int(b) for _a, b in ranges.values())
    rows = (
        await db.execute(
            select(
                PanelUsageHourBucket.hour_ts,
                func.coalesce(func.sum(PanelUsageHourBucket.raw_bytes), 0),
            )
            .where(
                PanelUsageHourBucket.hour_ts >= _align_down_hour(lo) - 3600,
                PanelUsageHourBucket.hour_ts < _align_up_hour(hi) + 3600,
            )
            .group_by(PanelUsageHourBucket.hour_ts)
        )
    ).all()
    by_ts = {
        int(ts): int(raw or 0)
        for ts, raw in rows
        if 0 < int(raw or 0)
    }
    if live_hour_ts:
        by_ts[int(live_hour_ts)] = max(0, int(live_hour_bytes or 0))
    out: dict[str, int] = {}
    for key, (start, end) in ranges.items():
        out[key] = sum(
            _overlap_bytes(ts, raw, int(start), int(end)) for ts, raw in by_ts.items()
        )
    return out


async def fleet_hour_of_day(
    db: AsyncSession,
    start_ts: int,
    end_ts: int,
    tz_offset_min: int,
) -> tuple[list[int], int | None, int]:
    """Local hour-of-day from sane panel buckets (not inflated per-user rows)."""
    rows = (
        await db.execute(
            select(
                PanelUsageHourBucket.hour_ts,
                func.coalesce(func.sum(PanelUsageHourBucket.raw_bytes), 0),
            )
            .where(
                PanelUsageHourBucket.hour_ts >= _align_down_hour(int(start_ts)) - 3600,
                PanelUsageHourBucket.hour_ts < _align_up_hour(int(end_ts)) + 3600,
            )
            .group_by(PanelUsageHourBucket.hour_ts)
        )
    ).all()
    by = [0] * 24
    for ts, raw in rows:
        raw_i = int(raw or 0)
        if raw_i <= 0:
            continue
        # Split half-hour timezones at the local clock boundary.
        ts = int(ts)
        split = ts + 3600 - (ts - tz_offset_min * 60) % 3600
        part = _overlap_bytes(ts, raw_i, int(start_ts), int(end_ts))
        first = _overlap_bytes(ts, raw_i, int(start_ts), min(split, int(end_ts)))
        by[_hod_index(ts, tz_offset_min)] += first
        by[_hod_index(split, tz_offset_min)] += part - first
    peak = max(range(24), key=lambda i: by[i]) if any(by) else None
    return by, peak, (by[peak] if peak is not None else 0)


async def prune_panel_analytics(db: AsyncSession) -> dict[str, int]:
    now = _utc_now()
    cut_hour = int((now - timedelta(days=_HOUR_RETENTION_DAYS)).timestamp())
    cut_test = now - timedelta(days=_TEST_RETENTION_DAYS)
    r1 = await db.execute(
        delete(PanelUsageHourBucket).where(PanelUsageHourBucket.hour_ts < cut_hour)
    )
    r2 = await db.execute(delete(PanelTestRun).where(PanelTestRun.ts < cut_test))
    await db.commit()
    return {
        "hour_buckets": int(r1.rowcount or 0),
        "test_runs": int(r2.rowcount or 0),
    }


def _is_good_config(raw: dict[str, Any]) -> bool:
    try:
        avg = float(raw.get("avg_ping") if raw.get("avg_ping") is not None else -1)
    except (TypeError, ValueError):
        avg = -1.0
    try:
        stab = float(raw.get("stability_pct") if raw.get("stability_pct") is not None else -1)
    except (TypeError, ValueError):
        stab = -1.0
    try:
        pkt = float(
            raw.get("packet_loss_pct") if raw.get("packet_loss_pct") is not None else -1
        )
    except (TypeError, ValueError):
        pkt = -1.0
    has_pkt = bool(raw.get("has_packet_loss"))
    try:
        dl = float(raw.get("download_kbps") or 0)
    except (TypeError, ValueError):
        dl = 0.0
    if avg <= 0 and dl <= 0 and stab <= 0:
        return False
    if avg > 0 and avg > _GOOD_PING_MS:
        return False
    if stab > 0 and stab < _GOOD_STABILITY:
        return False
    if has_pkt and pkt >= 0 and pkt > _GOOD_PACKET_LOSS:
        return False
    return True


def _all_ops_ok(raw: dict[str, Any]) -> bool:
    """True when every known operator has a positive ping sample."""
    ops = raw.get("operator_pings") or raw.get("operators") or []
    if not isinstance(ops, list) or not ops:
        # Fallback: multiple devices often means multi-network coverage
        try:
            return int(raw.get("device_count") or 0) >= 2 and float(
                raw.get("avg_ping") or -1
            ) > 0
        except (TypeError, ValueError):
            return False
    seen: set[str] = set()
    ok: set[str] = set()
    for item in ops:
        if not isinstance(item, dict):
            continue
        code = str(item.get("operator") or item.get("op") or "").lower().strip()
        if code not in ("irancell", "mci", "rightel"):
            continue
        seen.add(code)
        try:
            ping = float(item.get("ping_ms") if item.get("ping_ms") is not None else -1)
        except (TypeError, ValueError):
            ping = -1.0
        has = bool(item.get("has_sample", ping > 0))
        if has and ping > 0:
            ok.add(code)
    if len(seen) >= 3:
        return len(ok) >= 3
    # If hub only sent subset, require all present ones OK and at least 2
    return len(seen) >= 2 and seen == ok


async def record_ping_rank_for_panels(
    db: AsyncSession,
    ranked: list[dict[str, Any]],
    *,
    workspace_items: list[Any] | None = None,
) -> dict[str, int]:
    """After apply_ping_rank: attribute scored configs to panels + store runs."""
    from app.services.config_orders import list_workspace

    if not ranked:
        return {"panels": 0}

    # Build fingerprint → panel names from workspace samples
    if workspace_items is None:
        ws = await list_workspace(db)
        workspace_items = list(ws.items)

    fp_panels: dict[tuple[str, int, str], list[str]] = {}
    for it in workspace_items:
        host = str(getattr(it, "host", "") or "").lower().strip()
        try:
            port = int(getattr(it, "port", 0) or 0)
        except (TypeError, ValueError):
            continue
        match = str(getattr(it, "match_host", "") or "").lower().strip()
        names = list(getattr(it, "panel_names", None) or [])
        if host and port > 0 and names:
            fp_panels[(host, port, match)] = [str(n) for n in names if n]

    panels = {
        str(p.name): int(p.id)
        for p in (await db.execute(select(Panel))).scalars().all()
    }

    # Global quality order among scored items (for top-100)
    scored: list[tuple[float, dict[str, Any]]] = []
    for raw in ranked:
        try:
            avg = float(raw.get("avg_ping") if raw.get("avg_ping") is not None else -1)
        except (TypeError, ValueError):
            avg = -1.0
        try:
            dl = float(raw.get("download_kbps") or 0)
        except (TypeError, ValueError):
            dl = 0.0
        if not (avg > 0 or dl > 0 or _is_good_config(raw)):
            # still count tested if any positive metric
            try:
                stab = float(raw.get("stability_pct") or -1)
            except (TypeError, ValueError):
                stab = -1.0
            if avg <= 0 and dl <= 0 and stab <= 0:
                continue
        # Lower avg_ping is better; unscored go last
        sort_key = avg if avg > 0 else 1e9
        scored.append((sort_key, raw))
    scored.sort(key=lambda x: x[0])
    top_keys = set()
    for i, (_, raw) in enumerate(scored[:100]):
        host = str(raw.get("host") or "").lower().strip()
        try:
            port = int(raw.get("port") or 0)
        except (TypeError, ValueError):
            continue
        match = str(raw.get("match_host") or "").lower().strip()
        top_keys.add((host, port, match))
        top_keys.add((host, port, ""))

    # Aggregate per panel
    agg: dict[int, dict[str, Any]] = {}
    for rank_i, (sort_key, raw) in enumerate(scored):
        host = str(raw.get("host") or "").lower().strip()
        try:
            port = int(raw.get("port") or 0)
        except (TypeError, ValueError):
            continue
        match = str(raw.get("match_host") or "").lower().strip()
        names = (
            fp_panels.get((host, port, match))
            or fp_panels.get((host, port, ""))
            or []
        )
        if not names:
            continue
        in_top = (host, port, match) in top_keys or (host, port, "") in top_keys
        good = _is_good_config(raw)
        all_ok = _all_ops_ok(raw)
        try:
            avg = float(raw.get("avg_ping") if raw.get("avg_ping") is not None else -1)
        except (TypeError, ValueError):
            avg = -1.0
        for name in names:
            pid = panels.get(name)
            if pid is None:
                continue
            a = agg.setdefault(
                pid,
                {
                    "tested": 0,
                    "in_top100": 0,
                    "good": 0,
                    "all_ops_ok": 0,
                    "ping_sum": 0.0,
                    "ping_n": 0,
                },
            )
            a["tested"] += 1
            if in_top:
                a["in_top100"] += 1
            if good:
                a["good"] += 1
            if all_ok:
                a["all_ops_ok"] += 1
            if avg > 0:
                a["ping_sum"] += avg
                a["ping_n"] += 1

    now = _utc_now()
    touched = 0
    for pid, a in agg.items():
        st = await _get_or_create_panel_state(db, pid)
        st.tests_total = int(st.tests_total or 0) + 1
        st.configs_tested_total = int(st.configs_tested_total or 0) + int(a["tested"])
        st.top100_total = int(st.top100_total or 0) + int(a["in_top100"])
        st.good_total = int(st.good_total or 0) + int(a["good"])
        st.all_ops_ok_total = int(st.all_ops_ok_total or 0) + int(a["all_ops_ok"])
        st.last_test_at = now
        avg_ping = (a["ping_sum"] / a["ping_n"]) if a["ping_n"] else -1.0
        db.add(
            PanelTestRun(
                panel_id=int(pid),
                ts=now,
                tested=int(a["tested"]),
                in_top100=int(a["in_top100"]),
                good=int(a["good"]),
                all_ops_ok=int(a["all_ops_ok"]),
                avg_ping=float(avg_ping),
                detail={
                    "scored_global": len(scored),
                    "rank_hint": "lower_avg_ping_first",
                },
            )
        )
        touched += 1
    await db.flush()
    logger.info("panel test analytics recorded panels=%s scored=%s", touched, len(scored))
    return {"panels": touched, "scored": len(scored)}


async def _sum_panel_hours(
    db: AsyncSession, panel_id: int, start_ts: int, end_ts: int
) -> int:
    if int(end_ts) <= int(start_ts):
        return 0
    lo = _align_down_hour(int(start_ts))
    hi = _align_up_hour(int(end_ts))
    rows = (
        await db.execute(
            select(PanelUsageHourBucket.hour_ts, PanelUsageHourBucket.raw_bytes).where(
                PanelUsageHourBucket.panel_id == int(panel_id),
                PanelUsageHourBucket.hour_ts >= lo,
                PanelUsageHourBucket.hour_ts < hi,
            )
        )
    ).all()
    return sum(
        _overlap_bytes(int(ts), int(raw or 0), int(start_ts), int(end_ts))
        for ts, raw in rows
    )


async def _hour_rows_panel(
    db: AsyncSession, panel_id: int, start_ts: int, end_ts: int
) -> list[PanelUsageHourBucket]:
    res = await db.execute(
        select(PanelUsageHourBucket)
        .where(
            PanelUsageHourBucket.panel_id == int(panel_id),
            PanelUsageHourBucket.hour_ts >= int(start_ts),
            PanelUsageHourBucket.hour_ts < int(end_ts),
        )
        .order_by(PanelUsageHourBucket.hour_ts.asc())
    )
    return list(res.scalars().all())


_SYS_ONLINE_MAX_AGE_SEC = 90.0
_SYS_FAMILY = frozenset({"marzban", "pasarguard", "rebecca", "guard"})
_sys_refresh_lock = asyncio.Lock()


def _panel_host_key(base_url: str) -> str:
    from urllib.parse import urlparse

    raw = (base_url or "").strip()
    u = urlparse(raw)
    host = (u.hostname or "").lower().strip()
    if not host:
        return raw.lower()
    port = u.port
    if port:
        return f"{host}:{int(port)}"
    scheme = (u.scheme or "https").lower()
    if scheme == "http":
        return f"{host}:80"
    return f"{host}:443"


def _parse_system_stats_payload(data: object) -> dict[str, int] | None:
    if not isinstance(data, dict):
        return None
    online_raw = (
        data.get("online_users")
        if "online_users" in data
        else data.get("users_online")
        if "users_online" in data
        else data.get("online")
    )
    try:
        online = max(0, int(online_raw or 0))
    except (TypeError, ValueError):
        return None
    try:
        bw_in = max(0, int(data.get("incoming_bandwidth") or 0))
    except (TypeError, ValueError):
        bw_in = 0
    try:
        bw_out = max(0, int(data.get("outgoing_bandwidth") or 0))
    except (TypeError, ValueError):
        bw_out = 0
    return {
        "online": online,
        "bw_in": bw_in,
        "bw_out": bw_out,
        "bw_total": bw_in + bw_out,
    }


async def _fetch_panel_system_stats(panel: Panel) -> dict[str, int] | None:
    """Live GET /api/system (Marzban-family) — online_users ≈ last 2 minutes on PG."""
    ptype = str(getattr(panel.type, "value", panel.type) or "").lower()
    if ptype not in _SYS_FAMILY:
        return None
    from app.adapters.factory import _build_local

    adapter = _build_local(panel)
    try:
        authed = getattr(adapter, "_authed", None)
        if not callable(authed):
            return None
        client, headers = await asyncio.wait_for(authed(), timeout=8.0)
        resp = await asyncio.wait_for(
            client.get("/api/system", headers=headers),
            timeout=10.0,
        )
        if getattr(resp, "status_code", 0) != 200:
            return None
        try:
            data = resp.json()
        except Exception:  # noqa: BLE001
            return None
        return _parse_system_stats_payload(data)
    except Exception:  # noqa: BLE001
        logger.debug(
            "panel system stats failed id=%s", getattr(panel, "id", None), exc_info=True
        )
        return None
    finally:
        close = getattr(adapter, "close", None)
        if callable(close):
            try:
                await close()
            except Exception:  # noqa: BLE001
                pass


def _meta_sys_age_sec(meta: dict | None, *, now: datetime | None = None) -> float | None:
    if not isinstance(meta, dict):
        return None
    raw = meta.get("sys_online_at")
    if not raw:
        return None
    try:
        ts = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        age = ((_as_utc(now) or _utc_now()) - ts).total_seconds()
        return float(age)
    except Exception:  # noqa: BLE001
        return None


async def refresh_panel_system_stats(
    db: AsyncSession,
    *,
    force: bool = False,
    max_age_sec: float = _SYS_ONLINE_MAX_AGE_SEC,
    overall_timeout: float = 18.0,
) -> dict[str, int]:
    """Pull /api/system online+bandwidth into ``panel.meta`` (host-aware cache)."""
    if _sys_refresh_lock.locked() and not force:
        return {"skipped": 1, "busy": 1}
    async with _sys_refresh_lock:
        now = _utc_now()
        panels = list(
            (
                await db.execute(
                    select(Panel).where(Panel.is_active.is_(True)).order_by(Panel.id)
                )
            )
            .scalars()
            .all()
        )
        todo: list[Panel] = []
        for pan in panels:
            ptype = str(getattr(pan.type, "value", pan.type) or "").lower()
            if ptype not in _SYS_FAMILY:
                continue
            meta = pan.meta if isinstance(pan.meta, dict) else {}
            age = _meta_sys_age_sec(meta, now=now)
            if (
                force
                or age is None
                or age > float(max_age_sec)
                or meta.get("sys_online_users") is None
            ):
                todo.append(pan)
        if not todo:
            return {"panels": 0, "fresh": len(panels)}

        async def _one(pan: Panel) -> tuple[int, dict[str, int] | None]:
            try:
                got = await asyncio.wait_for(
                    _fetch_panel_system_stats(pan), timeout=12.0
                )
            except Exception:  # noqa: BLE001
                got = None
            return int(pan.id), got

        try:
            results = await asyncio.wait_for(
                asyncio.gather(*(_one(p) for p in todo), return_exceptions=True),
                timeout=max(4.0, float(overall_timeout)),
            )
        except asyncio.TimeoutError:
            results = []
            logger.warning("refresh_panel_system_stats overall timeout")

        updated = 0
        iso = now.isoformat()
        by_id = {int(p.id): p for p in todo}
        for item in results:
            if isinstance(item, BaseException):
                continue
            pid, got = item
            if not got:
                continue
            pan = by_id.get(int(pid))
            if pan is None:
                continue
            meta = dict(pan.meta) if isinstance(pan.meta, dict) else {}
            meta["sys_online_users"] = int(got["online"])
            meta["sys_online_at"] = iso
            meta["sys_bw_in"] = int(got["bw_in"])
            meta["sys_bw_out"] = int(got["bw_out"])
            meta["sys_bw_total"] = int(got["bw_total"])
            meta["sys_bw_at"] = iso
            meta["analytics_live_source"] = "system_api"
            pan.meta = meta
            updated += 1
        if updated:
            try:
                await db.commit()
            except Exception:  # noqa: BLE001
                logger.debug("sys stats meta commit failed", exc_info=True)
                try:
                    await db.rollback()
                except Exception:  # noqa: BLE001
                    pass
        return {"panels": updated, "tried": len(todo)}


async def unified_online_snapshot(
    db: AsyncSession,
    *,
    with_attrs: bool = False,
    max_age_sec: float = _SYS_ONLINE_MAX_AGE_SEC,
    refresh_if_stale: bool = True,
) -> dict[str, Any]:
    """Canonical «آنلاین الان» from panel ``/api/system`` (host-deduped).

    PasarGuard counts users with ``online_at`` in the last ~2 minutes. Direct and
    Tunnel rows that share one host/port contribute once to ``total_online``.
    """
    _ = with_attrs
    now = _utc_now()
    stale_limit = min(float(max_age_sec) + 30.0, 120.0)

    def _collect(panels_in: list[Panel]) -> tuple[
        list[dict[str, Any]], dict[str, tuple[int, int, str]], datetime | None
    ]:
        out: list[dict[str, Any]] = []
        hosts: dict[str, tuple[int, int, str]] = {}
        freshest_ts: datetime | None = None
        host_age: dict[str, float] = {}
        for pan in panels_in:
            meta = pan.meta if isinstance(pan.meta, dict) else {}
            if meta.get("sys_online_users") is None:
                continue
            try:
                online = max(0, int(meta.get("sys_online_users") or 0))
            except (TypeError, ValueError):
                continue
            age = _meta_sys_age_sec(meta, now=now)
            if age is None or age > stale_limit:
                # Ignore ancient meta (e.g. Nov-era leftovers).
                continue
            host = _panel_host_key(str(pan.base_url or ""))
            out.append(
                {
                    "panel_id": int(pan.id),
                    "name": str(pan.name or ""),
                    "online": online,
                    "host": host,
                    "operators": {},
                    "brands": {},
                }
            )
            prev = hosts.get(host)
            if prev is None or age < host_age[host]:
                hosts[host] = (online, int(pan.id), str(pan.name or ""))
                host_age[host] = age
            try:
                ts = datetime.fromisoformat(
                    str(meta.get("sys_online_at") or "").replace("Z", "+00:00")
                )
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                if freshest_ts is None or ts > freshest_ts:
                    freshest_ts = ts
            except Exception:  # noqa: BLE001
                pass
        return out, hosts, freshest_ts

    panels = list(
        (
            await db.execute(
                select(Panel).where(Panel.is_active.is_(True)).order_by(Panel.id)
            )
        )
        .scalars()
        .all()
    )
    by_panel, host_best, freshest = _collect(panels)
    need_refresh = refresh_if_stale or not by_panel
    if need_refresh:
        try:
            await asyncio.wait_for(
                refresh_panel_system_stats(
                    db,
                    force=not by_panel,
                    max_age_sec=max_age_sec,
                    overall_timeout=16.0,
                ),
                timeout=17.0,
            )
            # Re-read after commit so ORM sees new meta JSON.
            db.expire_all()
            panels = list(
                (
                    await db.execute(
                        select(Panel)
                        .where(Panel.is_active.is_(True))
                        .order_by(Panel.id)
                    )
                )
                .scalars()
                .all()
            )
            by_panel, host_best, freshest = _collect(panels)
        except Exception:  # noqa: BLE001
            logger.debug("unified online refresh failed", exc_info=True)

    if not by_panel:
        # Fallback: local traffic cursors (legacy) so UI never goes blank.
        local = await _online_breakdown(db)
        if local.get("available"):
            local = dict(local)
            local["source"] = "astra_traffic"
            return local
        return {
            "available": False,
            "source": "none",
            "total_online": 0,
            "panel_online_total": 0,
            "by_panel": [],
            "panels": [],
            "operators": {},
            "brands": {},
            "updated_at": None,
        }

    total = sum(v[0] for v in host_best.values())
    panel_slots = sum(int(x["online"]) for x in by_panel)
    by_panel.sort(key=lambda x: (-int(x["online"]), int(x["panel_id"])))
    return {
        "available": True,
        "source": "remote_system",
        "total_online": int(total),
        "panel_online_total": int(panel_slots),
        "by_panel": by_panel,
        "panels": by_panel,
        "operators": {},
        "brands": {},
        "updated_at": freshest.isoformat() if freshest else now.isoformat(),
        "hosts": [
            {
                "host": host,
                "online": online,
                "panel_id": pid,
                "name": name,
            }
            for host, (online, pid, name) in sorted(
                host_best.items(), key=lambda kv: -kv[1][0]
            )
        ],
    }


async def live_usage_period_totals(
    db: AsyncSession,
    *,
    tz_offset_min: int = 0,
    persist: bool = False,
) -> dict[str, int]:
    """Same «این ساعت» / «امروز» math as panel overview (live − watermark).

    Users analytics must use this — hour buckets alone under-count vs marks.
    """
    now = _utc_now()
    periods = _period_starts(now, tz_offset_min)
    day = int(periods["day"])
    chart_hour = int(periods["grid_hour"])

    usage_map = await live_panel_raw_and_weighted(db)
    live_totals = {int(pid): int(v["raw"]) for pid, v in usage_map.items()}
    weighted_totals = {
        int(pid): int(v["weighted"]) for pid, v in usage_map.items()
    }

    states = {
        int(s.panel_id): s
        for s in (await db.execute(select(PanelUsageState))).scalars().all()
    }
    total_live = 0
    total_weighted = 0
    total_hour = 0
    total_day = 0
    total_hour_w = 0
    total_day_w = 0
    marks_touched = False
    panel_ids = set(live_totals) | set(states)
    # Include panels with zero live but existing state
    for (pid,) in (await db.execute(select(Panel.id))).all():
        panel_ids.add(int(pid))

    now_ts = int(now.timestamp())
    # ~500Mbps sustained — anything larger is a stale-mark dump, not traffic.
    _MAX_BPS = 500_000_000 / 8.0
    max_hour_bytes = max(
        30 * 1024 * 1024,
        int(max(1, now_ts - chart_hour) * _MAX_BPS),
    )
    max_day_bytes = max(
        max_hour_bytes,
        int(max(1, now_ts - day) * _MAX_BPS),
    )

    for pid in panel_ids:
        live = int(live_totals.get(pid, 0))
        live_w = int(weighted_totals.get(pid, 0))
        st = states.get(pid)
        if st is None and persist:
            st = await _get_or_create_panel_state(db, pid)
            states[pid] = st
            marks_touched = True
        mark_h_ts = int(getattr(st, "period_hour_ts", 0) or 0) if st else 0
        mark_h_raw = (
            max(0, int(getattr(st, "period_hour_raw", 0) or 0)) if st else 0
        )
        mark_d_ts = int(getattr(st, "period_day_ts", 0) or 0) if st else 0
        mark_d_raw = (
            max(0, int(getattr(st, "period_day_raw", 0) or 0)) if st else 0
        )
        if st is not None and mark_h_ts == chart_hour and mark_h_raw > live > 0:
            mark_h_raw = live
        if st is not None and mark_d_ts == day and mark_d_raw > live > 0:
            mark_d_raw = live
        h, new_h_ts, new_h_raw = _period_from_live_mark(
            live,
            mark_ts=mark_h_ts,
            mark_raw=mark_h_raw,
            period_ts=chart_hour,
            bucket=0,
        )
        d, new_d_ts, new_d_raw = _period_from_live_mark(
            live,
            mark_ts=mark_d_ts,
            mark_raw=mark_d_raw,
            period_ts=day,
            bucket=0,
        )
        # Stale watermark on the current period → reseed instead of TB spikes.
        reseated = False
        if h > max_hour_bytes:
            h = 0
            new_h_ts = chart_hour
            new_h_raw = live
            reseated = True
        if d > max_day_bytes:
            d = max(h, 0)
            new_d_ts = day
            new_d_raw = max(0, live - d)
            reseated = True
        d = max(d, h)
        if st is not None and (persist or reseated):
            st.period_hour_ts = new_h_ts
            st.period_hour_raw = new_h_raw
            st.period_day_ts = new_d_ts
            st.period_day_raw = new_d_raw
            marks_touched = True
        h_w = _scale_weighted(h, live, live_w)
        d_w = _scale_weighted(d, live, live_w)
        total_live += live
        total_weighted += live_w
        total_hour += h
        total_day += d
        total_hour_w += h_w
        total_day_w += d_w

    if marks_touched:
        try:
            await db.commit()
        except Exception:  # noqa: BLE001
            logger.debug("live period totals commit failed", exc_info=True)
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass

    return {
        "raw_current": int(total_live),
        "weighted_current": int(total_weighted),
        "raw_hour": int(total_hour),
        "raw_day": int(total_day),
        "weighted_hour": int(total_hour_w),
        "weighted_day": int(total_day_w),
    }


async def _online_breakdown(db: AsyncSession) -> dict[str, Any]:
    """Online users by panel from Astra traffic cursors (not remote panel APIs).

    Prefer per-panel ``PanelUserTrafficState.online_since``. Users only marked
    online globally are attributed to the panel where they have the most raw
    traffic. If nothing is marked online, ``available`` is false so UI can hide it.
    """
    online_rows = list(
        (
            await db.execute(
                select(PanelUserTrafficState).where(
                    PanelUserTrafficState.online_since.is_not(None)
                )
            )
        )
        .scalars()
        .all()
    )
    by_panel: dict[int, set[int]] = {}
    online_uids: set[int] = set()
    for r in online_rows:
        by_panel.setdefault(int(r.panel_id), set()).add(int(r.user_id))
        online_uids.add(int(r.user_id))

    global_online = {
        int(s.user_id)
        for s in (
            await db.execute(
                select(UserUsageState).where(UserUsageState.online_since.is_not(None))
            )
        )
        .scalars()
        .all()
    }
    missing = global_online - online_uids
    if missing:
        acc_rows = (
            await db.execute(
                select(
                    PanelAccount.user_id,
                    PanelAccount.panel_id,
                    PanelAccount.used_traffic,
                ).where(
                    PanelAccount.user_id.in_(list(missing)),
                    PanelAccount.status.in_(
                        (
                            PanelAccountStatus.active,
                            PanelAccountStatus.error,
                            PanelAccountStatus.pending,
                        )
                    ),
                )
            )
        ).all()
        best: dict[int, tuple[int, int]] = {}
        for uid, pid, raw in acc_rows:
            uid_i, pid_i, raw_i = int(uid), int(pid), int(raw or 0)
            prev = best.get(uid_i)
            if prev is None or raw_i > prev[1]:
                best[uid_i] = (pid_i, raw_i)
        for uid_i, (pid_i, _) in best.items():
            by_panel.setdefault(pid_i, set()).add(uid_i)
            online_uids.add(uid_i)

    all_online = online_uids | global_online
    panels_out = [
        {
            "panel_id": pid,
            "online": len(uids),
            "operators": {},
            "brands": {},
        }
        for pid, uids in sorted(by_panel.items(), key=lambda kv: -len(kv[1]))
    ]
    total = len(all_online)
    panel_slots = sum(len(v) for v in by_panel.values())
    return {
        "available": total > 0,
        "source": "astra_traffic",
        "total_online": total,
        "panel_online_total": panel_slots,
        "by_panel": panels_out,
        "operators": {},
        "brands": {},
    }


def _chart_hour_bytes(*, live: int, bucket: int, pending: int) -> int:
    """Bytes for the current chart column (e.g. 19:30→now).

    After a flush, ``pending`` is ~0 and ``bucket`` holds the column total.
    Before flush, ``bucket + pending`` recovers unsampled live growth without
    the aggressive caps used elsewhere for stale-cursor safety.
    """
    live_i = max(0, int(live or 0))
    if live_i <= 0:
        return 0
    return min(live_i, max(0, int(bucket or 0)) + max(0, int(pending or 0)))


async def _recorded_weights(db, start):
    if db.get_bind().dialect.name != "postgresql":
        return {}, set()
    from sqlalchemy import text
    coverage = set(await db.scalars(text(
        "SELECT hour_ts FROM astra_meter_coverage WHERE hour_ts >= :start"
    ), {"start": start}))
    rows = await db.execute(text("""
        SELECT panel_id, hour_ts, bytes FROM astra_panel_weighted_hours
        WHERE hour_ts >= :start
          AND hour_ts > (SELECT min(hour_ts) FROM astra_meter_coverage)
    """), {"start": start})
    return {(pid, ts): size for pid, ts, size in rows}, coverage


async def build_panel_overview(
    db: AsyncSession,
    *,
    tz_offset_min: int = 0,
    sync_astra: bool = True,
    persist: bool = True,
) -> dict[str, Any]:
    """Panel analytics overview for the admin UI.

    ``persist=False`` / ``sync_astra=False`` = pure read path for the page load
    (no commits). Refresh uses a separate sync+flush.
    """
    # SQLite-only: shorten lock wait. Never run PRAGMA on Postgres — it aborts
    # the transaction and the whole overview collapses to empty stats.
    if not persist and not sync_astra:
        try:
            from app.core.database import _IS_SQLITE
            from sqlalchemy import text as _sql_text

            if _IS_SQLITE:
                await db.execute(_sql_text("PRAGMA busy_timeout=2500"))
        except Exception:  # noqa: BLE001
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass

    now = _utc_now()
    periods = _period_starts(now, tz_offset_min)
    day = int(periods["day"])
    day_end = int(periods["day_end"])
    # Same bucket as the chart's current column (UTC-aligned hour start).
    grid_hour = int(periods["grid_hour"])
    chart_hour = grid_hour
    chart_hour_end = grid_hour + 3600
    tz_off = int(periods["tz_offset_min"])
    g_start = grid_hour - 23 * 3600

    # All panels: «این ساعت» = Σ (مصرف‌الان همهٔ یوزرها − مصرف اول ساعت)
    # for every panel. Astra still gets a live Xray sync below.
    panel_orm = list(
        (await db.execute(select(Panel).order_by(Panel.id.asc()))).scalars().all()
    )
    # Snapshot attrs now — later sync/commit can expire ORM instances.
    panels = [
        {
            "id": int(p.id),
            "name": str(p.name or ""),
            "type": str(getattr(p.type, "value", p.type)),
            "is_active": bool(getattr(p, "is_active", True)),
        }
        for p in panel_orm
    ]
    if sync_astra:
        # Seed before sync so Xray growth lands in the current chart hour
        try:
            pre_map = await live_panel_raw_and_weighted(db)
            pre_live = {pid: int(v["raw"]) for pid, v in pre_map.items()}
            for p in panels:
                pre_live.setdefault(int(p["id"]), 0)
            await ensure_panel_cursors_seeded(db, pre_live, now=now)
        except Exception:  # noqa: BLE001
            logger.debug("ensure panel cursors seeded failed", exc_info=True)
        try:
            await asyncio.wait_for(
                sync_astra_panels_live(
                    db, timeout_per_panel=2.5, rebuild_on_limit=False
                ),
                timeout=3.5,
            )
        except Exception:  # noqa: BLE001
            logger.debug("astra sync before panel overview failed", exc_info=True)

    try:
        usage_map = await live_panel_raw_and_weighted(db)
    except Exception:  # noqa: BLE001
        logger.exception("live_panel_raw_and_weighted failed")
        usage_map = {}
    panel_ids = {int(p["id"]) for p in panels}
    live_totals = {
        pid: int(v["raw"])
        for pid, v in usage_map.items()
        if int(pid) in panel_ids
    }
    weighted_totals = {
        pid: int(v["weighted"])
        for pid, v in usage_map.items()
        if int(pid) in panel_ids
    }
    for p in panels:
        live_totals.setdefault(int(p["id"]), 0)
        weighted_totals.setdefault(int(p["id"]), 0)

    # Flush unsampled growth (all panels) into the current chart column
    if persist:
        try:
            if not sync_astra:
                await ensure_panel_cursors_seeded(db, live_totals, now=now)
            await flush_live_deltas_to_hours(db, live_totals, now=now)
        except Exception:  # noqa: BLE001
            logger.debug("flush live deltas before overview failed", exc_info=True)

    states = {
        int(s.panel_id): s
        for s in (await db.execute(select(PanelUsageState))).scalars().all()
        if int(s.panel_id) in panel_ids
    }

    accounts_by_panel: dict[int, int] = {
        int(pid): int(cnt or 0)
        for pid, cnt in (
            await db.execute(
                select(PanelAccount.panel_id, func.count())
                .where(
                    PanelAccount.status.in_(
                        (
                            PanelAccountStatus.active,
                            PanelAccountStatus.error,
                            PanelAccountStatus.pending,
                        )
                    )
                )
                .group_by(PanelAccount.panel_id)
            )
        ).all()
    }

    # Buckets: 24h chart + current chart-hour — every panel
    bucket_rows = (
        await db.execute(
            select(
                PanelUsageHourBucket.panel_id,
                PanelUsageHourBucket.hour_ts,
                PanelUsageHourBucket.raw_bytes,
            ).where(
                PanelUsageHourBucket.panel_id.in_(list(panel_ids) or [0]),
                PanelUsageHourBucket.hour_ts >= min(g_start, day) - 3600,
                PanelUsageHourBucket.hour_ts <= grid_hour,
            )
        )
    ).all()
    covered_hours = {int(row[1]) for row in bucket_rows}
    weights, coverage = await _recorded_weights(db, g_start - 3600)
    covered_hours.update(coverage)
    day_weights = {}
    day_map: dict[int, int] = {}
    hour_map: dict[int, int] = {}
    raw_by_ts: dict[int, int] = {g_start + i * 3600: 0 for i in range(24)}
    w_by_ts: dict[int, int] = {g_start + i * 3600: 0 for i in range(24)}
    for pid, ts, raw in bucket_rows:
        pid_i, ts_i, raw_i = int(pid), int(ts), max(0, int(raw or 0))
        if pid_i not in panel_ids:
            continue
        live_r = int(live_totals.get(pid_i, 0))
        live_w = int(weighted_totals.get(pid_i, 0))
        # Exact chart column (grid hour), e.g. 10:30→11:30 local in IR
        if ts_i == chart_hour:
            hour_map[pid_i] = hour_map.get(pid_i, 0) + raw_i
        od = _overlap_bytes(ts_i, raw_i, day, day_end)
        if od:
            day_map[pid_i] = day_map.get(pid_i, 0) + od
        weighted = weights.get((pid_i, ts_i), _scale_weighted(raw_i, live_r, live_w))
        day_weights[pid_i] = day_weights.get(pid_i, 0) + _overlap_bytes(ts_i, weighted, day, day_end)
        if ts_i in raw_by_ts:
            raw_by_ts[ts_i] += raw_i
            w_by_ts[ts_i] += weighted

    rows: list[dict[str, Any]] = []
    total_live = 0
    total_weighted = 0
    total_pending = 0
    total_hour = 0
    total_day = 0
    total_hour_w = 0
    total_day_w = 0
    marks_touched = False
    for p in panels:
        pid = int(p["id"])
        st = states.get(pid)
        if st is None and persist:
            st = await _get_or_create_panel_state(db, pid)
            states[pid] = st
            marks_touched = True
        live = int(live_totals.get(pid, 0))
        live_w = int(weighted_totals.get(pid, 0))
        cursor = int(st.last_raw_total or 0) if st else 0
        seeded = bool(st and st.last_sample_at is not None)
        bucket_d = int(day_map.get(pid, 0))
        mark_h_ts = int(getattr(st, "period_hour_ts", 0) or 0) if st else 0
        mark_h_raw = (
            max(0, int(getattr(st, "period_hour_raw", 0) or 0)) if st else 0
        )
        mark_d_ts = int(getattr(st, "period_day_ts", 0) or 0) if st else 0
        mark_d_raw = (
            max(0, int(getattr(st, "period_day_raw", 0) or 0)) if st else 0
        )
        pending = _pending_bytes(live=live, cursor=cursor, seeded=seeded)
        # «این ساعت» = live − watermark at chart-hour start (all users on panel)
        if st is not None and mark_h_ts == chart_hour and mark_h_raw > live > 0:
            mark_h_raw = live
        h, new_h_ts, new_h_raw = _period_from_live_mark(
            live,
            mark_ts=mark_h_ts,
            mark_raw=mark_h_raw,
            period_ts=chart_hour,
            bucket=0,
        )
        d, new_d_ts, new_d_raw = _period_from_live_mark(
            live,
            mark_ts=mark_d_ts,
            mark_raw=mark_d_raw,
            period_ts=day,
            bucket=0,
        )
        d = max(d, h)
        if bucket_d > 0 and bucket_d <= max(d, 1) * 2 + pending:
            d = max(d, min(live, bucket_d + pending) if live else bucket_d)
        if db.get_bind().dialect.name == "postgresql":
            h, d, pending = hour_map.get(pid, 0), bucket_d, 0
        if persist and st is not None:
            st.period_hour_ts = new_h_ts
            st.period_hour_raw = new_h_raw
            st.period_day_ts = new_d_ts
            st.period_day_raw = new_d_raw
            marks_touched = True
        h_w = weights.get((pid, chart_hour), _scale_weighted(h, live, live_w))
        d_w = day_weights.get(pid, _scale_weighted(d, live, live_w))
        total_live += live
        total_weighted += live_w
        total_pending += pending
        total_hour += h
        total_day += d
        total_hour_w += h_w
        total_day_w += d_w
        rows.append(
            {
                "panel_id": pid,
                "name": p["name"],
                "type": p["type"],
                "is_active": p["is_active"],
                "accounts": accounts_by_panel.get(pid, 0),
                "online": 0,
                "raw": {
                    "current_total": live,
                    "pending": pending,
                    "hour": h,
                    "day": d,
                    "week": 0,
                    "month": 0,
                    "lifetime_cursor": cursor,
                },
                "weighted": {
                    "current_total": live_w,
                    "hour": h_w,
                    "day": d_w,
                },
                "compare_hour_pct": None,
                "tests": {
                    "runs": int(getattr(st, "tests_total", 0) or 0) if st else 0,
                    "configs_tested": 0,
                    "top100": 0,
                    "good": 0,
                    "all_ops_ok": 0,
                    "last_test_at": None,
                    "last_run": None,
                },
            }
        )

    if marks_touched and persist:
        try:
            await db.commit()
        except Exception:  # noqa: BLE001
            logger.debug("panel period mark commit failed", exc_info=True)
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass

    # Match the effective user consumption shown on the dashboard.
    dash_weighted = int(await db.scalar(text("""
        SELECT coalesce(sum(CASE WHEN data_limit > 0 AND used_traffic > data_limit
                                 THEN data_limit ELSE used_traffic END),0)
        FROM users
    """)) or 0)

    # Keep every chart column on the same recorded-bucket basis. The live
    # watermarks used by the panel cards may be missing or just initialized.

    rows.sort(
        key=lambda r: (-int(r["raw"]["current_total"] or 0), r["name"])
    )

    def _top_row(key: str) -> dict[str, Any] | None:
        if not rows:
            return None
        best = max(rows, key=lambda r: int(r["raw"].get(key) or 0))
        val = int(best["raw"].get(key) or 0)
        if val <= 0:
            return None
        return {
            "panel_id": best["panel_id"],
            "name": best["name"],
            "raw_bytes": val,
            "metric": key,
        }

    from app.services.panel_comparison import hourly_registration_excess

    registration_excess = await hourly_registration_excess(db, g_start, grid_hour)
    global_hourly = []
    for i in range(24):
        ts = g_start + i * 3600
        raw_i = int(raw_by_ts.get(ts, 0))
        w_i = int(w_by_ts.get(ts, 0))
        excess = [row for row in registration_excess.get(ts, ()) if row["panel_id"] in panel_ids]
        global_hourly.append(
            {
                "hour_ts": ts,
                "raw_bytes": raw_i,
                "observed": ts in covered_hours,
                "weighted_bytes": w_i,
                "is_current": ts == grid_hour,
                "registration_excess": excess,
            }
        )

    by_hod = [0] * 24
    for ts, raw in raw_by_ts.items():
        by_hod[_hod_index(int(ts), tz_off)] += int(raw or 0)
    peak_hod = max(range(24), key=lambda h: by_hod[h]) if any(by_hod) else None

    # Live panel /api/system online (host-deduped total).
    online_info: dict[str, Any]
    try:
        online_info = await unified_online_snapshot(
            db, with_attrs=False, refresh_if_stale=bool(sync_astra or persist)
        )
    except Exception:  # noqa: BLE001
        logger.debug("panel overview online snapshot failed", exc_info=True)
        online_info = {
            "available": False,
            "source": "none",
            "total_online": 0,
            "panel_online_total": 0,
            "by_panel": [],
            "operators": {},
            "brands": {},
        }
    online_by_pid = {
        int(x["panel_id"]): int(x.get("online") or 0)
        for x in list(online_info.get("by_panel") or [])
        if x.get("panel_id") is not None
    }
    for r in rows:
        r["online"] = int(online_by_pid.get(int(r["panel_id"]), 0))
    show_online = bool(online_info.get("available"))

    top_day_list = [
        {
            "panel_id": r["panel_id"],
            "name": r["name"],
            "raw_bytes": int(r["raw"]["current_total"] or 0),
            "current_total": int(r["raw"]["current_total"] or 0),
            "online": int(r.get("online") or 0),
        }
        for r in rows
        if int(r["raw"]["current_total"] or 0) > 0
    ][:12]

    return {
        "generated_at": now.isoformat(),
        "tz_offset_min": tz_off,
        "show_online": show_online,
        "online": {
            "available": show_online,
            "source": str(online_info.get("source") or "none"),
            "total_online": int(online_info.get("total_online") or 0),
            "panel_online_total": int(online_info.get("panel_online_total") or 0),
            "by_panel": list(online_info.get("by_panel") or []),
            "operators": dict(online_info.get("operators") or {}),
            "brands": dict(online_info.get("brands") or {}),
            "updated_at": online_info.get("updated_at"),
        },
        "totals": {
            "raw_current": total_live,
            "weighted_current": int(dash_weighted),
            "account_weighted": total_weighted,
            "raw_pending": total_pending,
            "raw_hour": total_hour,
            "weighted_hour": total_hour_w,
            "raw_day": total_day,
            "weighted_day": total_day_w,
            "panels": len(panels),
        },
        "top": {
            "by_current": _top_row("current_total"),
            "by_hour": _top_row("hour"),
            "by_day": _top_row("day"),
        },
        "top_day_panels": top_day_list,
        "global_hourly": global_hourly,
        "hour_of_day": {
            "bytes": by_hod,
            "peak_hour": peak_hod,
            "peak_bytes": by_hod[peak_hod] if peak_hod is not None else 0,
        },
        "panels": rows,
        "chart_hour_ts": chart_hour,
        "chart_hour_end_ts": chart_hour_end,
        "note": (
            "همهٔ پنل‌ها. خام = Σ مصرف همهٔ یوزرهای هر پنل. با ضریب = همان × ضریب گروه. "
            "«این ساعت» = از شروع ستون نمودار تا الان: برای هر پنل (مصرف‌الان − مصرف‌اول‌ساعت) "
            "جمع زده می‌شود."
        ),
    }


async def build_panel_detail(
    db: AsyncSession,
    panel_id: int,
    *,
    tz_offset_min: int = 0,
) -> dict[str, Any]:
    panel = await db.get(Panel, int(panel_id))
    if panel is None:
        raise KeyError("panel")
    now = _utc_now()
    periods = _period_starts(now, tz_offset_min)
    day = int(periods["day"])
    day_end = int(periods["day_end"])
    week = int(periods["week"])
    week_end = int(periods["week_end"])
    month = int(periods["month"])
    next_month_ts = int(periods["next_month"])
    prev_month = int(periods["prev_month"])
    grid_hour = int(periods["grid_hour"])
    # Match overview/chart: current column start → now
    hour = grid_hour
    hour_end = grid_hour + 3600
    tz_off = int(periods["tz_offset_min"])

    st = await _get_or_create_panel_state(db, int(panel_id))
    try:
        from app.models.panel import PanelType

        if panel.type == PanelType.astra:
            from app.services import astra_node as astra_node_svc

            await astra_node_svc.sync_traffic_from_xray(
                db, panel, timeout=1.5, rebuild_on_limit=False
            )
            await db.commit()
            st = await _get_or_create_panel_state(db, int(panel_id))
    except Exception:  # noqa: BLE001
        logger.debug("astra sync before panel detail failed", exc_info=True)
    try:
        usage_map = await live_panel_raw_and_weighted(db, only_panel=int(panel_id))
    except Exception:  # noqa: BLE001
        logger.exception("live usage for panel detail failed")
        usage_map = {}
    live_total = int(usage_map.get(int(panel_id), {}).get("raw", 0))
    live_weighted = int(usage_map.get(int(panel_id), {}).get("weighted", 0))
    try:
        await flush_live_deltas_to_hours(
            db, {int(panel_id): live_total}, now=now
        )
        st = await _get_or_create_panel_state(db, int(panel_id))
    except Exception:  # noqa: BLE001
        logger.debug("flush before panel detail failed", exc_info=True)
    cursor = int(st.last_raw_total or 0)
    seeded = bool(st.last_sample_at is not None)
    pending = _pending_bytes(live=live_total, cursor=cursor, seeded=seeded)
    if db.get_bind().dialect.name == "postgresql":
        pending = 0
    bucket_h = await _sum_panel_hours(db, panel_id, hour, hour_end)
    bucket_d = await _sum_panel_hours(db, panel_id, day, day_end)
    cur_h = _chart_hour_bytes(
        live=live_total, bucket=bucket_h, pending=pending
    )
    cur_d = _chart_hour_bytes(
        live=live_total, bucket=bucket_d, pending=pending
    )
    if db.get_bind().dialect.name == "postgresql":
        cur_h, cur_d = bucket_h, bucket_d
    elif cur_d < cur_h:
        cur_d = cur_h
    st.period_hour_ts = hour
    st.period_hour_raw = max(0, live_total - cur_h)
    st.period_day_ts = day
    st.period_day_raw = max(0, live_total - cur_d)
    try:
        await db.commit()
    except Exception:  # noqa: BLE001
        logger.debug("panel detail mark commit failed", exc_info=True)
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass
    cur_h_w = _scale_weighted(cur_h, live_total, live_weighted)
    cur_d_w = _scale_weighted(cur_d, live_total, live_weighted)
    prev_h = min(await _sum_panel_hours(db, panel_id, hour - 3600, hour), live_total)
    prev_d = min(await _sum_panel_hours(db, panel_id, day - 86400, day), live_total)
    cur_w = min(
        (await _sum_panel_hours(db, panel_id, week, week_end)) + pending, live_total
    )
    prev_w = min(
        await _sum_panel_hours(db, panel_id, week - 7 * 86400, week), live_total
    )
    cur_m = min(
        (await _sum_panel_hours(db, panel_id, month, next_month_ts)) + pending,
        live_total,
    )
    prev_m = min(await _sum_panel_hours(db, panel_id, prev_month, month), live_total)

    series_start = grid_hour - 47 * 3600
    buckets = await _hour_rows_panel(db, panel_id, series_start, grid_hour + 3600)
    weights, coverage = await _recorded_weights(db, series_start)
    by_h = {int(b.hour_ts): b for b in buckets}
    cur_h_w = weights.get((panel_id, grid_hour), cur_h_w)
    cur_d_w = sum(_overlap_bytes(ts, weights.get((panel_id, ts),
                    _scale_weighted(b.raw_bytes, live_total, live_weighted)), day, day_end)
                  for ts, b in by_h.items())
    hourly = []
    for i in range(48):
        ts = series_start + i * 3600
        b = by_h.get(ts)
        raw = int(b.raw_bytes or 0) if b else 0
        if i == 47:
            raw += pending
        sc = int(b.sample_count or 0) if b else 0
        on_sum = int(b.online_sum or 0) if b else 0
        avg_online = (on_sum / sc) if sc else 0.0
        hourly.append(
            {
                "hour_ts": ts,
                "raw_bytes": raw,
                "observed": b is not None or ts in coverage or raw > 0,
                "weighted_bytes": weights.get((panel_id, ts), _scale_weighted(raw, live_total, live_weighted)),
                "is_current": i == 47,
                "avg_online": round(avg_online, 2),
                "online_peak": int(b.online_peak or 0) if b else 0,
            }
        )

    heat_start = grid_hour - 14 * 86400
    heat_rows = await _hour_rows_panel(db, panel_id, heat_start, grid_hour + 3600)
    by_hod = [0] * 24
    for b in heat_rows:
        by_hod[_hod_index(int(b.hour_ts), tz_off)] += int(b.raw_bytes or 0)
    if pending:
        by_hod[_hod_index(grid_hour, tz_off)] += pending
    peak_hod = max(range(24), key=lambda h: by_hod[h]) if any(by_hod) else None

    try:
        online_info = await unified_online_snapshot(
            db, with_attrs=False, refresh_if_stale=False
        )
    except Exception:  # noqa: BLE001
        online_info = await _online_breakdown(db)
    show_online = bool(online_info.get("available"))
    panel_online = next(
        (
            x
            for x in list(online_info.get("by_panel") or [])
            if int(x.get("panel_id") or 0) == int(panel_id)
        ),
        {"online": 0, "operators": {}, "brands": {}},
    )
    if not show_online:
        panel_online = {"online": 0, "operators": {}, "brands": {}}

    tests = list(
        (
            await db.execute(
                select(PanelTestRun)
                .where(PanelTestRun.panel_id == int(panel_id))
                .order_by(PanelTestRun.ts.desc())
                .limit(30)
            )
        )
        .scalars()
        .all()
    )

    accounts_n = int(
        (
            await db.execute(
                select(func.count())
                .select_from(PanelAccount)
                .where(
                    PanelAccount.panel_id == int(panel_id),
                    PanelAccount.status.in_(
                        (
                            PanelAccountStatus.active,
                            PanelAccountStatus.error,
                            PanelAccountStatus.pending,
                        )
                    ),
                )
            )
        ).scalar()
        or 0
    )

    from app.services import panel_account_comparison, panel_comparison
    return {
        "comparison": await panel_comparison.summary(db, panel),
        "account_comparison": await panel_account_comparison.detail(db, panel),
        "panel_id": int(panel.id),
        "name": panel.name,
        "type": getattr(panel.type, "value", panel.type),
        "is_active": bool(getattr(panel, "is_active", True)),
        "accounts": accounts_n,
        "show_online": show_online,
        "online": panel_online,
        "tz_offset_min": tz_off,
        "lifetime_raw": cursor,
        "current_total": live_total,
        "current_weighted": live_weighted,
        "pending_raw": pending,
        "weighted": {
            "current_total": live_weighted,
            "hour": cur_h_w,
            "day": cur_d_w,
        },
        "compare": {
            "hour": {
                "current": cur_h,
                "previous": prev_h,
                "change_pct": _pct_change(cur_h, prev_h),
                "weighted": cur_h_w,
            },
            "day": {
                "current": cur_d,
                "previous": prev_d,
                "change_pct": _pct_change(cur_d, prev_d),
                "weighted": cur_d_w,
            },
            "week": {
                "current": cur_w,
                "previous": prev_w,
                "change_pct": _pct_change(cur_w, prev_w),
            },
            "month": {
                "current": cur_m,
                "previous": prev_m,
                "change_pct": _pct_change(cur_m, prev_m),
            },
        },
        "hourly": hourly,
        "hour_of_day": {
            "bytes": by_hod,
            "peak_hour": peak_hod,
            "peak_bytes": by_hod[peak_hod] if peak_hod is not None else 0,
        },
        "tests": {
            "runs": int(st.tests_total or 0) if st else 0,
            "configs_tested": int(st.configs_tested_total or 0) if st else 0,
            "top100": int(st.top100_total or 0) if st else 0,
            "good": int(st.good_total or 0) if st else 0,
            "all_ops_ok": int(st.all_ops_ok_total or 0) if st else 0,
            "last_run": (
                {
                    "tested": int(tests[0].tested or 0),
                    "in_top100": int(tests[0].in_top100 or 0),
                    "good": int(tests[0].good or 0),
                    "all_ops_ok": int(tests[0].all_ops_ok or 0),
                    "avg_ping": float(tests[0].avg_ping or -1),
                    "ts": tests[0].ts.isoformat() if tests[0].ts else None,
                }
                if tests
                else None
            ),
            "history": [
                {
                    "ts": t.ts.isoformat() if t.ts else None,
                    "tested": int(t.tested or 0),
                    "in_top100": int(t.in_top100 or 0),
                    "good": int(t.good or 0),
                    "all_ops_ok": int(t.all_ops_ok or 0),
                    "avg_ping": float(t.avg_ping or -1),
                }
                for t in tests
            ],
        },
    }
