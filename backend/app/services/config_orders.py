"""Global subscription link order keyed by host:port[+match_host]."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import threading
import time
from typing import Any

from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.adapters.factory import get_adapter
from app.adapters.http_utils import is_share_link, is_subscription_ref
from app.models.config_link_order import ConfigLinkOrder
from app.models.group import Group, UserGroup
from app.models.panel import Panel, PanelType
from app.models.user import PanelAccount, PanelAccountStatus, User, UserStatus
from app.schemas.config_order import (
    ConfigOrderItemIn,
    ConfigOrderItemOut,
    ConfigOrderWorkspaceOut,
)
from app.services import orchestrator
from app.services.config_locations import (
    extract_link_endpoint,
    extract_link_match_host,
    extract_link_path,
    extract_link_remark_key,
    match_host_sni_only,
    normalize_host,
    normalize_match_host,
    try_normalize_endpoint,
)
from app.services.group_configs import _parse_link_meta

logger = logging.getLogger(__name__)

# Dedicated probe on every active panel — only for Config Order page.
ORDER_SAMPLE_USERNAME = "astra_order_sample"
ORDER_SAMPLE_NOTE = "نمونه ترتیب کانفیگ — حذف دستی نکنید"

_lock = threading.RLock()
# (host, port, match_host) → sort index (0-based)
_order_idx: dict[tuple[str, int, str], int] = {}
# (host, port, match_host) → last multi-device avg ping (ms); missing = unscored
_ping_avg: dict[tuple[str, int, str], float] = {}
# Per-ISP maps from ping-hub operator_pings (mci / irancell / rightel)
_operator_ping: dict[str, dict[tuple[str, int, str], float]] = {}
_operator_order_idx: dict[str, dict[tuple[str, int, str], int]] = {}
_loaded = False
_saved_order_read_at = 0.0
_SAVED_ORDER_KEY = "astra:config-order:saved:v1"
_op_maps_ver: int = -1
_REDIS_OP_BLOB_KEY = b"astra:op_ping_maps:blob"
_REDIS_OP_VER_KEY = b"astra:op_ping_maps:ver"
_KNOWN_PING_OPS = frozenset({"mci", "irancell", "rightel"})
# Minimum scored fingerprints before an ISP map is trusted for /sub
_OP_MAP_MIN_SCORED = 3


def _fp_key(host: str, port: int, match_host: str = "") -> tuple[str, int, str]:
    return (host, int(port), match_host or "")


def _fp_key_str(key: tuple[str, int, str]) -> str:
    return f"{key[0]}|{int(key[1])}|{key[2] or ''}"


def _parse_fp_key_str(raw: str) -> tuple[str, int, str] | None:
    parts = str(raw or "").split("|", 2)
    if len(parts) != 3:
        return None
    try:
        port = int(parts[1])
    except (TypeError, ValueError):
        return None
    host = (parts[0] or "").strip().lower()
    if not host or port < 1 or port > 65535:
        return None
    return (host, port, (parts[2] or "").strip().lower())


def _sni_core(match_host: str) -> str:
    """Strip Astra ``|ob|remark`` suffix so order ↔ sample fingerprints align."""
    try:
        return normalize_match_host(match_host_sni_only(match_host or ""))
    except ValueError:
        return (match_host_sni_only(match_host or "") or "").strip().lower()


def _find_sample(
    samples: dict[tuple[str, int, str], dict[str, Any]],
    host: str,
    port: int,
    match_host: str = "",
) -> dict[str, Any] | None:
    """Resolve a sample row for a saved order fingerprint (exact, then fuzzy).

    Saved order often stores plain SNI while the live sample uses ``sni|ob|name``
    (Astra outbounds). Exact-only lookup falsely marks hundreds as «not in sample»
    and reconcile then drops them — breaking sub numbering / visibility.
    """
    if not samples:
        return None
    key = _fp_key(host, int(port), match_host or "")
    hit = samples.get(key)
    if hit is not None:
        return hit
    core = _sni_core(match_host or "")
    empty = _fp_key(host, int(port), "")
    if empty in samples:
        return samples[empty]
    # Prefer sample whose SNI core matches (with or without |ob|remark)
    candidates: list[dict[str, Any]] = []
    for sk, sample in samples.items():
        if sk[0] != host or int(sk[1]) != int(port):
            continue
        if _sni_core(sk[2] or "") == core:
            candidates.append(sample)
    if candidates:
        # Prefer the |ob| slot when several share the same SNI
        for sample in candidates:
            if "|ob|" in str(sample.get("match_host") or ""):
                return sample
        return candidates[0]
    # Last resort: any sample on same host:port
    for sk, sample in samples.items():
        if sk[0] == host and int(sk[1]) == int(port):
            return sample
    return None


def apply_cache(rows: list[ConfigLinkOrder]) -> None:
    next_map: dict[tuple[str, int, str], int] = {}
    next_ping: dict[tuple[str, int, str], float] = {}
    ordered = sorted(rows, key=lambda r: (int(r.sort_order or 0), int(r.id or 0)))
    for i, row in enumerate(ordered):
        try:
            host = normalize_host(row.host)
            port = int(row.port)
            match = normalize_match_host(getattr(row, "match_host", None) or "")
        except (ValueError, TypeError):
            continue
        if port < 1 or port > 65535:
            continue
        key = _fp_key(host, port, match)
        # Keep earliest sort_order when www./non-www collapse to the same key
        if key in next_map:
            continue
        next_map[key] = i
        try:
            avg = getattr(row, "avg_ping", None)
            avg_f = float(avg) if avg is not None else None
        except (TypeError, ValueError):
            avg_f = None
        if avg_f is not None and avg_f >= 0:
            next_ping[key] = avg_f
    with _lock:
        global _order_idx, _ping_avg, _loaded
        _order_idx = next_map
        _ping_avg = next_ping
        _loaded = True


async def refresh_cache(db: AsyncSession) -> int:
    result = await db.execute(select(ConfigLinkOrder))
    rows = list(result.scalars().all())
    apply_cache(rows)
    return len(rows)


def _refresh_saved_order_from_redis() -> None:
    global _saved_order_read_at, _order_idx
    now = time.monotonic()
    with _lock:
        if now < _saved_order_read_at:
            return
        _saved_order_read_at = now + 1
    try:
        from app.core.redis_cache import get_redis

        client = get_redis()
        raw = client.get(_SAVED_ORDER_KEY) if client is not None else None
        if raw is not None:
            rows = json.loads(raw)
            with _lock:
                _order_idx = {tuple(key): i for i, key in enumerate(rows)}
    except Exception:  # noqa: BLE001
        logger.debug("shared saved-order read failed", exc_info=True)


def publish_saved_order() -> None:
    try:
        from app.core.redis_cache import get_redis

        client = get_redis()
        if client is not None:
            with _lock:
                keys = list(_order_idx)
            client.set(_SAVED_ORDER_KEY, json.dumps(keys))
    except Exception:  # noqa: BLE001
        logger.warning("shared saved-order publish failed", exc_info=True)


def order_index_map() -> dict[tuple[str, int, str], int]:
    with _lock:
        return dict(_order_idx)


def is_manual_order_locked() -> bool:
    """Admin locked drag-order — app tests must not rewrite sub arrangement."""
    try:
        from app.services.site_settings import get_config_order_manual

        return bool(get_config_order_manual())
    except Exception:  # noqa: BLE001
        return False


def to_ping_operator(raw: str | None) -> str | None:
    """Normalize ISP/operator label for ping-based sub ordering.

    Only ``mci`` / ``irancell`` / ``rightel`` produce a dedicated map.
    ``other`` / empty / unknown → ``None`` (global averages).
    """
    text = " ".join(str(raw or "").split()).strip().lower()
    if not text or text in ("other", "unknown", "global", "-"):
        return None
    aliases = {
        "همراه اول": "mci",
        "همراه‌اول": "mci",
        "mci": "mci",
        "hamrah": "mci",
        "hamrahaval": "mci",
        "ایرانسل": "irancell",
        "iranell": "irancell",
        "irancell": "irancell",
        "mtn": "irancell",
        "رایتل": "rightel",
        "rightel": "rightel",
        "ritele": "rightel",
    }
    mapped = aliases.get(text, text)
    if mapped in _KNOWN_PING_OPS:
        return mapped
    return None


def _op_map_ready(op: str) -> bool:
    """True when this ISP has enough scored fingerprints to drive /sub."""
    with _lock:
        ping_map = _operator_ping.get(op) or {}
        order_map = _operator_order_idx.get(op) or {}
    scored = sum(1 for v in ping_map.values() if v is not None and float(v) > 0)
    if scored >= _OP_MAP_MIN_SCORED:
        return True
    return len(order_map) >= _OP_MAP_MIN_SCORED


def has_operator_order_map(operator: str | None) -> bool:
    """True when a per-ISP ping rank map is loaded for this operator."""
    _pull_operator_maps_from_redis()
    op = to_ping_operator(operator)
    if not op:
        return False
    return _op_map_ready(op)


def _publish_operator_maps() -> None:
    """Share per-ISP ping/order maps with sibling uvicorn workers via Redis."""
    global _op_maps_ver
    try:
        from app.core.redis_cache import get_redis

        client = get_redis()
        if client is None:
            return
        with _lock:
            blob = {
                "ping": {
                    op: {_fp_key_str(k): float(v) for k, v in (mp or {}).items()}
                    for op, mp in _operator_ping.items()
                },
                "order": {
                    op: {_fp_key_str(k): int(v) for k, v in (mp or {}).items()}
                    for op, mp in _operator_order_idx.items()
                },
            }
        import json

        payload = json.dumps(blob, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        pipe = client.pipeline(transaction=False)
        pipe.set(_REDIS_OP_BLOB_KEY, payload)
        pipe.incr(_REDIS_OP_VER_KEY)
        results = pipe.execute()
        ver = int(results[1] or 0)
        with _lock:
            _op_maps_ver = ver
    except Exception as exc:  # noqa: BLE001
        logger.debug("op ping maps redis publish failed: %s", exc)


def _pull_operator_maps_from_redis() -> None:
    """Adopt newer per-ISP maps published by another worker (or after restart)."""
    global _op_maps_ver, _operator_ping, _operator_order_idx
    try:
        from app.core.redis_cache import get_redis

        client = get_redis()
        if client is None:
            return
        raw_ver = client.get(_REDIS_OP_VER_KEY)
        ver = int(raw_ver or 0)
        with _lock:
            if _op_maps_ver >= 0 and ver == _op_maps_ver:
                return
        raw = client.get(_REDIS_OP_BLOB_KEY)
        if not raw:
            with _lock:
                _op_maps_ver = ver
            return
        import json

        if isinstance(raw, (bytes, bytearray)):
            data = json.loads(raw.decode("utf-8", errors="ignore"))
        else:
            data = json.loads(str(raw))
        ping_in = data.get("ping") if isinstance(data, dict) else None
        order_in = data.get("order") if isinstance(data, dict) else None
        next_ping: dict[str, dict[tuple[str, int, str], float]] = {}
        next_order: dict[str, dict[tuple[str, int, str], int]] = {}
        if isinstance(ping_in, dict):
            for op_raw, mp in ping_in.items():
                op = to_ping_operator(str(op_raw))
                if not op or not isinstance(mp, dict):
                    continue
                bucket: dict[tuple[str, int, str], float] = {}
                for k_raw, v in mp.items():
                    key = _parse_fp_key_str(str(k_raw))
                    if key is None:
                        continue
                    try:
                        avg = float(v)
                    except (TypeError, ValueError):
                        continue
                    if avg > 0:
                        bucket[key] = avg
                if bucket:
                    next_ping[op] = bucket
        if isinstance(order_in, dict):
            for op_raw, mp in order_in.items():
                op = to_ping_operator(str(op_raw))
                if not op or not isinstance(mp, dict):
                    continue
                bucket_o: dict[tuple[str, int, str], int] = {}
                for k_raw, v in mp.items():
                    key = _parse_fp_key_str(str(k_raw))
                    if key is None:
                        continue
                    try:
                        bucket_o[key] = int(v)
                    except (TypeError, ValueError):
                        continue
                if bucket_o:
                    next_order[op] = bucket_o
        with _lock:
            _operator_ping = next_ping
            _operator_order_idx = next_order
            _op_maps_ver = ver
    except Exception as exc:  # noqa: BLE001
        logger.debug("op ping maps redis pull failed: %s", exc)


def _apply_operator_maps(
    ping_maps: dict[str, dict[tuple[str, int, str], float]],
    order_maps: dict[str, dict[tuple[str, int, str], int]],
) -> None:
    with _lock:
        global _operator_ping, _operator_order_idx
        _operator_ping = {
            op: dict(mp) for op, mp in ping_maps.items() if op in _KNOWN_PING_OPS
        }
        _operator_order_idx = {
            op: dict(mp) for op, mp in order_maps.items() if op in _KNOWN_PING_OPS
        }
    _publish_operator_maps()


def _resolve_order_key(
    host: str,
    port: int,
    match: str,
    remark: str = "",
    *,
    operator: str | None = None,
) -> tuple[str, int, str] | None:
    """Best matching fingerprint key present in the order/ping caches."""
    op = to_ping_operator(operator)
    with _lock:
        op_ping = _operator_ping.get(op or "") if op else None
        op_order = _operator_order_idx.get(op or "") if op else None

        def _hit(key: tuple[str, int, str]) -> bool:
            if op and (
                (op_order is not None and key in op_order)
                or (op_ping is not None and key in op_ping)
            ):
                return True
            return key in _order_idx or key in _ping_avg

        if remark:
            ob_key = _fp_key(
                host, port, f"{match}|ob|{remark}" if match else f"|ob|{remark}"
            )
            if _hit(ob_key):
                return ob_key
        exact = _fp_key(host, port, match)
        if _hit(exact):
            return exact
        if match:
            general = _fp_key(host, port, "")
            if _hit(general):
                return general
        return None


def link_order_index(link: str, *, operator: str | None = None) -> int:
    """Sort rank for a share link; large number if not in the list.

    When ``operator`` has a loaded ISP map, that map's index wins; otherwise
    the global (multi-device) config-order index is used.
    """
    _refresh_saved_order_from_redis()
    if operator:
        _pull_operator_maps_from_redis()
    op = to_ping_operator(operator)
    ep = extract_link_endpoint(link)
    if not ep:
        return 10**6
    host, port = ep
    match = extract_link_match_host(link) or ""
    remark = extract_link_remark_key(link)
    norm = try_normalize_endpoint(host, port, match)
    if not norm:
        return 10**6
    host, port, match = norm
    key = _resolve_order_key(host, port, match, remark or "", operator=op)
    if key is None:
        return 10**6
    with _lock:
        if op:
            op_map = _operator_order_idx.get(op) or {}
            if key in op_map:
                return int(op_map[key])
        return int(_order_idx.get(key, 10**6))


def link_avg_ping(link: str, *, operator: str | None = None) -> float:
    """Average ping (ms) for a share link; ``-1`` if unscored.

    With ``operator`` set to mci/irancell/rightel, prefer that ISP's samples
    from ping-hub. Falls back to the multi-device global average.
    """
    _pull_operator_maps_from_redis()
    op = to_ping_operator(operator)
    ep = extract_link_endpoint(link)
    if not ep:
        return -1.0
    host, port = ep
    match = extract_link_match_host(link) or ""
    remark = extract_link_remark_key(link)
    norm = try_normalize_endpoint(host, port, match)
    if not norm:
        return -1.0
    host, port, match = norm
    key = _resolve_order_key(host, port, match, remark or "", operator=op)
    if key is None:
        return -1.0
    with _lock:
        if op:
            op_ping = (_operator_ping.get(op) or {}).get(key)
            if op_ping is not None:
                try:
                    v = float(op_ping)
                    if v > 0:
                        return v
                except (TypeError, ValueError):
                    pass
        avg = _ping_avg.get(key)
    if avg is None:
        return -1.0
    try:
        v = float(avg)
    except (TypeError, ValueError):
        return -1.0
    return v if v >= 0 else -1.0


def _normalize_label(raw: str | None) -> str | None:
    text = " ".join(str(raw or "").split()).strip()
    if not text:
        return None
    return text[:128]


async def _get_order_sample_user(db: AsyncSession) -> User | None:
    result = await db.execute(
        select(User)
        .where(User.username == ORDER_SAMPLE_USERNAME)
        .options(
            selectinload(User.groups),
            selectinload(User.panel_accounts).selectinload(PanelAccount.panel),
        )
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def _ensure_order_sample_user(db: AsyncSession) -> User:
    user = await _get_order_sample_user(db)
    if user is not None:
        if user.note != ORDER_SAMPLE_NOTE:
            user.note = ORDER_SAMPLE_NOTE
        if user.status != UserStatus.active:
            user.status = UserStatus.active
        await db.flush()
        return user
    user = User(
        username=ORDER_SAMPLE_USERNAME,
        status=UserStatus.active,
        data_limit=0,
        expire=0,
        note=ORDER_SAMPLE_NOTE,
        proxy_settings={},
    )
    db.add(user)
    await db.flush()
    reloaded = await _get_order_sample_user(db)
    return reloaded or user


async def _all_enabled_group_ids(db: AsyncSession) -> list[int]:
    result = await db.execute(
        select(Group.id)
        .where(Group.is_disabled.is_(False))
        .order_by(Group.id.asc())
    )
    return [int(gid) for gid in result.scalars().all()]


async def _resolve_order_sample_targets(
    db: AsyncSession,
) -> list[tuple[Panel, dict, int]]:
    """Same targets as creating a user with every enabled sales group.

    One (panel, config, group_id) per GroupPanel — not a merged one-account-per-panel
    probe (that inflated fingerprints vs real multi-group users).
    """
    gids = await _all_enabled_group_ids(db)
    if not gids:
        return []
    return await orchestrator.resolve_panels_for_groups(db, gids)


async def _sync_order_sample_groups(
    db: AsyncSession, user: User, group_ids: list[int]
) -> None:
    """Keep order-sample membership identical to an all-groups user."""
    await db.execute(delete(UserGroup).where(UserGroup.user_id == user.id))
    for i, gid in enumerate(group_ids):
        db.add(UserGroup(user_id=user.id, group_id=int(gid), sort_order=i))
    await db.flush()


async def _wipe_order_sample_on_remotes(
    db: AsyncSession,
    user: User,
    targets: list[tuple[Panel, dict, int]],
) -> None:
    """Hard-delete every previous order-probe remote (panel×group), then wipe local rows."""
    existing = list(
        (
            await db.execute(
                select(PanelAccount)
                .where(PanelAccount.user_id == user.id)
                .options(selectinload(PanelAccount.panel))
            )
        )
        .scalars()
        .all()
    )

    panel_map: dict[int, Panel] = {int(p.id): p for p, _c, _g in targets}
    for acc in existing:
        if acc.panel is not None:
            panel_map[int(acc.panel_id)] = acc.panel

    async def _remote_delete(panel: Panel, account: PanelAccount | None) -> None:
        remote_name = (account.remote_username if account else None) or user.username
        adapter = None
        try:
            adapter = get_adapter(panel, for_delete=True)
            await asyncio.wait_for(
                adapter.delete_user(
                    remote_name,
                    account.remote_id if account else None,
                ),
                timeout=4.0,
            )
        except Exception:  # noqa: BLE001
            pass
        if adapter is not None:
            try:
                await adapter.close()  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                pass

    # One remote DELETE per local account (unique remote_username when multi-group)
    jobs: list[tuple[Panel, PanelAccount | None]] = []
    seen_names: set[tuple[int, str]] = set()
    for acc in existing:
        panel = panel_map.get(int(acc.panel_id))
        if panel is None:
            continue
        rname = (acc.remote_username or user.username or "").strip()
        key = (int(panel.id), rname)
        if key in seen_names:
            continue
        seen_names.add(key)
        jobs.append((panel, acc))

    # Also try base username once per target panel (legacy merged probe)
    for panel, _c, _g in targets:
        key = (int(panel.id), user.username)
        if key in seen_names:
            continue
        seen_names.add(key)
        jobs.append((panel, None))

    if jobs:
        await asyncio.gather(*[_remote_delete(p, a) for p, a in jobs])

    for acc in existing:
        await db.delete(acc)
    await db.flush()


def _ingest_link(
    out: dict[tuple[str, int, str], dict[str, Any]],
    link: str,
    *,
    panel_name: str = "",
    group_name: str = "",
    label: str | None = None,
    protocol: str | None = None,
    distinct_remark: bool = False,
    category_name: str | None = None,
    usage_cost: float | None = None,
) -> None:
    raw = (link or "").strip()
    if not raw:
        return
    ep = extract_link_endpoint(raw)
    if not ep:
        return
    host, port = ep
    match = extract_link_match_host(raw) or ""
    remark_key = extract_link_remark_key(raw)
    if distinct_remark and remark_key:
        match = f"{match}|ob|{remark_key}" if match else f"|ob|{remark_key}"
    norm = try_normalize_endpoint(host, port, match)
    if not norm:
        return
    host, port, match = norm
    key = _fp_key(host, port, match)
    proto, remark, _ = _parse_link_meta(raw)
    panel_remark = (remark or "").strip() or None
    if key not in out:
        out[key] = {
            "host": host,
            "port": port,
            "match_host": match,
            "label": (label or "").strip() or None,
            "source_remark": panel_remark,
            "sample_link": raw,
            "protocol": protocol or proto or None,
            "panel_names": [],
            "group_names": [],
            "category_name": None,
            "usage_cost": None,
        }
    entry = out[key]
    if panel_name and panel_name not in entry["panel_names"]:
        entry["panel_names"].append(panel_name)
    if group_name and group_name not in entry["group_names"]:
        entry["group_names"].append(group_name)
    if label:
        entry["label"] = str(label).strip() or entry.get("label")
    elif not entry.get("label") and remark:
        entry["label"] = remark.strip() or None
    if panel_remark and not entry.get("source_remark"):
        entry["source_remark"] = panel_remark
    if not entry.get("sample_link"):
        entry["sample_link"] = raw
    if not entry.get("protocol") and (protocol or proto):
        entry["protocol"] = protocol or proto
    cat = (category_name or "").strip() or None
    if cat:
        prev_cat = (entry.get("category_name") or "").strip() or None
        # Prefer a real order_kind over «other» / empty when the same
        # fingerprint appears in multiple groups.
        if not prev_cat or (prev_cat == "other" and cat != "other"):
            entry["category_name"] = cat
    if usage_cost is not None:
        try:
            cost_f = float(usage_cost)
        except (TypeError, ValueError):
            cost_f = None
        if cost_f is not None and cost_f == cost_f and cost_f >= 0:
            prev = entry.get("usage_cost")
            try:
                prev_f = float(prev) if prev is not None else None
            except (TypeError, ValueError):
                prev_f = None
            if prev_f is None or cost_f < prev_f:
                entry["usage_cost"] = round(cost_f, 4)


def _endpoint_meta(host: str, port: int, match_host: str) -> dict[str, Any]:
    """Hide + flag fields for one fingerprint (same rules as subscription)."""
    from app.services.config_hides import is_endpoint_hidden
    from app.services.config_locations import resolve_location_for_endpoint

    match = match_host or ""
    hidden = is_endpoint_hidden(host, int(port), match)
    loc = resolve_location_for_endpoint(host, int(port), match)
    if loc:
        return {
            "hidden": hidden,
            "country_code": str(loc.get("country_code") or "") or None,
            "flag": str(loc.get("flag") or "") or None,
            "flag_exact": bool(loc.get("exact")),
        }
    return {
        "hidden": hidden,
        "country_code": None,
        "flag": None,
        "flag_exact": False,
    }


def _item_out(
    *,
    host: str,
    port: int,
    match_host: str,
    label: str | None,
    sort_order: int,
    in_sample: bool,
    sample: dict[str, Any] | None,
    avg_ping: float | None = None,
    device_count: int | None = None,
) -> ConfigOrderItemOut:
    meta = _endpoint_meta(host, port, match_host)
    s = sample or {}
    source_remark = (str(s.get("source_remark") or "").strip() or None)
    # If sample has no stored remark, fall back to parsing the share link
    if not source_remark:
        raw_link = str(s.get("sample_link") or "").strip()
        if raw_link:
            try:
                _p, rem, _ = _parse_link_meta(raw_link)
                source_remark = (rem or "").strip() or None
            except Exception:  # noqa: BLE001
                source_remark = None
    display = (label or "").strip() or None
    # Prefer showing the real panel remark as the primary title when label is
    # only a group tag / empty — keep source_remark for the secondary line.
    if not display and source_remark:
        display = source_remark
    cost_raw = s.get("usage_cost")
    try:
        cost_out = round(float(cost_raw), 4) if cost_raw is not None else None
    except (TypeError, ValueError):
        cost_out = None
    cat_out = (str(s.get("category_name") or "").strip() or None)
    return ConfigOrderItemOut(
        host=host,
        port=port,
        match_host=match_host,
        label=display,
        source_remark=source_remark,
        sort_order=sort_order,
        in_sample=in_sample,
        sample_link=s.get("sample_link"),
        protocol=s.get("protocol"),
        panel_names=list(s.get("panel_names") or []),
        group_names=list(s.get("group_names") or []),
        category_name=cat_out,
        usage_cost=cost_out,
        hidden=bool(meta["hidden"]),
        country_code=meta["country_code"],
        flag=meta["flag"],
        flag_exact=bool(meta["flag_exact"]),
        avg_ping=avg_ping,
        device_count=device_count,
    )


async def _sample_fingerprints(db: AsyncSession) -> dict[tuple[str, int, str], dict[str, Any]]:
    """Unique endpoints from RAW sample share links (every panel including Astra).

    Uses stored account.links, not collect_links_detailed — that rewrites remarks
    to ``#N. tag | username`` and would overwrite admin labels.
    """
    out: dict[tuple[str, int, str], dict[str, Any]] = {}
    result = await db.execute(
        select(User)
        .where(User.username == ORDER_SAMPLE_USERNAME)
        .options(
            selectinload(User.groups),
            selectinload(User.panel_accounts).selectinload(PanelAccount.panel),
        )
        .execution_options(populate_existing=True)
    )
    user = result.scalar_one_or_none()
    if user is None:
        return out

    groups_by_id = {int(g.id): g for g in (user.groups or []) if getattr(g, "id", None)}
    tag_by_gid: dict[int, str] = {}
    tag_by_panel: dict[int, str] = {}
    cost_by_gid: dict[int, float] = {}
    cat_by_gid: dict[int, str] = {}
    cost_by_panel: dict[int, float] = {}
    cat_by_panel: dict[int, str] = {}
    try:
        from app.models.group import Group, GroupPanel
        from app.services.ping_category_order import normalize_order_kind

        g_rows = await db.execute(
            select(
                Group.id,
                Group.config_tag,
                Group.name,
                Group.usage_cost,
                Group.order_kind,
            )
        )
        for gid, tag, gname, cost, order_kind in g_rows.all():
            if gid is None:
                continue
            gid_i = int(gid)
            t = _normalize_label(tag or "") or ""
            if t:
                tag_by_gid[gid_i] = t
            if gname and gid_i not in groups_by_id:
                # lightweight stand-in so account.group_id resolves name
                pass
            try:
                if cost is not None:
                    cost_by_gid[gid_i] = round(float(cost), 4)
            except (TypeError, ValueError):
                pass
            cat_by_gid[gid_i] = normalize_order_kind(order_kind)

        gp_rows = await db.execute(
            select(GroupPanel.panel_id, GroupPanel.group_id)
        )
        for pid, gid in gp_rows.all():
            if pid is None or gid is None:
                continue
            pid_i, gid_i = int(pid), int(gid)
            t = tag_by_gid.get(gid_i, "")
            if t and pid_i not in tag_by_panel:
                tag_by_panel[pid_i] = t
            if gid_i in cost_by_gid and pid_i not in cost_by_panel:
                cost_by_panel[pid_i] = cost_by_gid[gid_i]
            if gid_i in cat_by_gid and pid_i not in cat_by_panel:
                cat_by_panel[pid_i] = cat_by_gid[gid_i]
    except Exception:  # noqa: BLE001
        logger.debug("order-sample group tags/cost load failed", exc_info=True)
    for account in user.panel_accounts or []:
        st = getattr(account.status, "value", account.status)
        if st in (PanelAccountStatus.deleted.value, "deleted"):
            continue
        panel = account.__dict__.get("panel")
        if panel is not None and not bool(getattr(panel, "is_active", True)):
            continue
        panel_name = str(getattr(panel, "name", "") or "") if panel is not None else ""
        gid = getattr(account, "group_id", None)
        group_name = ""
        group_tag = ""
        category_name: str | None = None
        usage_cost: float | None = None
        if gid is not None:
            gid_i = int(gid)
            if gid_i in groups_by_id:
                g = groups_by_id[gid_i]
                group_name = str(getattr(g, "name", "") or "")
            group_tag = tag_by_gid.get(gid_i, "") or ""
            if not group_tag and gid_i in groups_by_id:
                group_tag = (
                    _normalize_label(
                        getattr(groups_by_id[gid_i], "config_tag", None) or ""
                    )
                    or ""
                )
            category_name = cat_by_gid.get(gid_i)
            usage_cost = cost_by_gid.get(gid_i)
        if not group_tag and panel is not None:
            group_tag = tag_by_panel.get(int(panel.id), "") or ""
        if category_name is None and panel is not None:
            category_name = cat_by_panel.get(int(panel.id))
        if usage_cost is None and panel is not None:
            usage_cost = cost_by_panel.get(int(panel.id))
        is_astra = (
            panel is not None
            and getattr(getattr(panel, "type", None), "value", getattr(panel, "type", None))
            in ("astra", PanelType.astra)
        )
        for link in account.links or []:
            text = str(link or "").strip()
            if not text or not is_share_link(text):
                continue
            _ingest_link(
                out,
                text,
                panel_name=panel_name,
                group_name=group_name,
                label=group_tag or None,
                distinct_remark=bool(is_astra),
                category_name=category_name,
                usage_cost=usage_cost,
            )
    return out


async def _workspace_inventory(
    db: AsyncSession,
    samples: dict[tuple[str, int, str], dict[str, Any]],
) -> tuple[dict[tuple[str, int, str], dict[str, Any]], int]:
    """Inventory from current panel definitions and existing share links.

    A pair of recent accounts covers legacy and current remote settings per
    group and panel. Only dedicated sample credentials are returned to clients.
    """
    from types import SimpleNamespace
    from app.models.astra_outbound import AstraOutbound
    from app.models.group import GroupPanel
    from app.services.astra_node import _client_links
    from app.services.ping_category_order import normalize_order_kind
    from app.services.sub_links import sanitize_vpn_share_link

    panels = list((await db.scalars(select(Panel).where(Panel.is_active.is_(True)))).all())
    astra_panels = {p.id: p for p in panels if p.type == PanelType.astra}
    inventory = {key: dict(item) for key, item in samples.items()}
    if astra_panels:
        outbounds = (await db.scalars(
            select(AstraOutbound).where(AstraOutbound.panel_id.in_(astra_panels))
            .order_by(AstraOutbound.panel_id, AstraOutbound.sort_order, AstraOutbound.id)
        )).all()
        group_by_panel = {}
        claims = (await db.execute(
            select(GroupPanel.panel_id, Group.name, Group.config_tag, Group.order_kind, Group.usage_cost)
            .join(Group, Group.id == GroupPanel.group_id)
            .where(GroupPanel.panel_id.in_(astra_panels), Group.is_disabled.is_(False))
            .order_by(Group.id)
        )).all()
        for pid, group_name, tag, kind, cost in claims:
            group_by_panel.setdefault(pid, []).append((group_name, tag, kind, cost))

        # Build route metadata from definitions without using any customer's UUID.
        definition_client = SimpleNamespace(uuid="00000000-0000-0000-0000-000000000000")
        native = {}
        for outbound in outbounds:
            panel = astra_panels[outbound.panel_id]
            for link in _client_links(panel, definition_client, [outbound]):
                for group_name, tag, kind, cost in group_by_panel.get(panel.id) or [("", "", "", None)]:
                    _ingest_link(native, link, panel_name=panel.name, group_name=group_name,
                                 label=tag, distinct_remark=True,
                                 category_name=normalize_order_kind(kind), usage_cost=cost)
        # Discard stale sample snapshots from panels whose outbound was disabled.
        names = {panel.name for panel in astra_panels.values()}
        inventory = {
            key: row for key, row in inventory.items()
            if key in native or not (row["panel_names"] and set(row["panel_names"]) <= names)
        }
        for key, row in native.items():
            row["sample_link"] = inventory.get(key, {}).get("sample_link")
            inventory[key] = row

    if db.get_bind().dialect.name == "postgresql":
        routes = (await db.execute(text("""
            SELECT p.name AS panel_name, g.name AS group_name, g.config_tag,
                   g.order_kind, g.usage_cost, cached.links
            FROM group_panels gp
            JOIN panels p ON p.id = gp.panel_id AND p.is_active IS TRUE AND p.type <> 'astra'
            JOIN groups g ON g.id = gp.group_id AND g.is_disabled IS FALSE
            CROSS JOIN LATERAL (
                SELECT pa.links
                FROM panel_accounts pa
                JOIN users u ON u.id = pa.user_id AND u.status IN ('active', 'on_hold')
                WHERE pa.panel_id = p.id AND pa.group_id = g.id
                  AND pa.status IN ('active', 'pending', 'error') AND jsonb_typeof(pa.links::jsonb) = 'array'
                  AND pa.links::jsonb <> '[]'::jsonb
                ORDER BY pa.id DESC LIMIT 2
            ) cached
            UNION ALL
            SELECT p.name, '', '', 'other', NULL, cached.links
            FROM panels p
            CROSS JOIN LATERAL (
                SELECT pa.links FROM panel_accounts pa
                JOIN users u ON u.id = pa.user_id AND u.status IN ('active', 'on_hold')
                WHERE pa.panel_id = p.id
                  AND pa.status IN ('active', 'pending', 'error') AND jsonb_typeof(pa.links::jsonb) = 'array'
                  AND pa.links::jsonb <> '[]'::jsonb
                ORDER BY pa.id DESC LIMIT 2
            ) cached
            WHERE p.is_active IS TRUE AND p.type <> 'astra'
        """))).mappings().all()
        fallback = {}
        for row in routes:
            for raw in row["links"]:
                link = sanitize_vpn_share_link(str(raw or ""))
                if not link or not is_share_link(link):
                    continue
                _ingest_link(fallback, link, panel_name=row["panel_name"],
                             group_name=row["group_name"], label=row["config_tag"],
                             category_name=normalize_order_kind(row["order_kind"]),
                             usage_cost=row["usage_cost"])
        for key, row in fallback.items():
            if key in inventory:
                for attr in ("panel_names", "group_names"):
                    inventory[key][attr] = list(dict.fromkeys([*inventory[key][attr], *row[attr]]))
            else:
                row["sample_link"] = None
                inventory[key] = row
    return inventory, len(panels)


async def list_workspace(db: AsyncSession) -> ConfigOrderWorkspaceOut:
    from app.services.site_settings import get_config_order_app_tests

    dedicated_samples = await _sample_fingerprints(db)
    samples, active_panels = await _workspace_inventory(db, dedicated_samples)
    result = await db.execute(
        select(ConfigLinkOrder).order_by(
            ConfigLinkOrder.sort_order.asc(), ConfigLinkOrder.id.asc()
        )
    )
    saved = list(result.scalars().all())

    items: list[ConfigOrderItemOut] = []
    seen: set[tuple[str, int, str]] = set()
    # Sample keys already covered via fuzzy match of a saved row
    covered_sample_keys: set[tuple[str, int, str]] = set()

    # 1) Saved order first (admin arrangement)
    for i, row in enumerate(saved):
        try:
            host = normalize_host(row.host)
            port = int(row.port)
            match = normalize_match_host(row.match_host or "")
        except (ValueError, TypeError):
            continue
        key = _fp_key(host, port, match)
        if key in seen:
            # www./non-www (or other normalize collapses) — keep earliest row
            continue
        sample = samples.get(key)
        if sample is None and "|ob|" not in match:
            candidates = [
                candidate for sk, candidate in samples.items()
                if sk[:2] == key[:2] and match_host_sni_only(sk[2]) == match
            ]
            if len(candidates) == 1:
                sample = candidates[0]
        # Prefer live sample fingerprint so UI / hide / sub stay aligned
        out_host, out_port, out_match = host, port, match
        if sample is not None:
            try:
                out_host = normalize_host(str(sample.get("host") or host))
                out_port = int(sample.get("port") or port)
                out_match = normalize_match_host(str(sample.get("match_host") or match))
            except (ValueError, TypeError):
                out_host, out_port, out_match = host, port, match
            sk = _fp_key(out_host, out_port, out_match)
            covered_sample_keys.add(sk)
            # Also mark exact sample dict key
            for sk2, s2 in samples.items():
                if s2 is sample:
                    covered_sample_keys.add(sk2)
                    break
        out_key = _fp_key(out_host, out_port, out_match)
        if out_key in seen:
            continue
        avg = getattr(row, "avg_ping", None)
        dcount = getattr(row, "device_count", None)
        try:
            avg_f = float(avg) if avg is not None else None
        except (TypeError, ValueError):
            avg_f = None
        try:
            dcount_i = int(dcount) if dcount is not None else None
        except (TypeError, ValueError):
            dcount_i = None
        items.append(
            _item_out(
                host=out_host,
                port=out_port,
                match_host=out_match,
                label=(sample or {}).get("label") or row.label,
                sort_order=len(items),
                in_sample=sample is not None,
                sample=sample,
                avg_ping=avg_f,
                device_count=dcount_i,
            )
        )
        seen.add(out_key)
        seen.add(key)

    # 2) New sample endpoints not yet ordered — append
    for key, sample in samples.items():
        if key in seen or key in covered_sample_keys:
            continue
        items.append(
            _item_out(
                host=sample["host"],
                port=sample["port"],
                match_host=sample["match_host"],
                label=sample.get("label"),
                sort_order=len(items),
                in_sample=True,
                sample=sample,
            )
        )
        seen.add(key)

    return ConfigOrderWorkspaceOut(
        items=items,
        sample_ready=bool(samples),
        total_sample_links=len(dedicated_samples),
        active_panel_count=active_panels,
        inventory_panel_count=len({name for row in samples.values() for name in row["panel_names"]}),
        ordered_count=len(saved),
        manual_lock=is_manual_order_locked(),
        app_tests_enabled=get_config_order_app_tests(),
    )


async def apply_ping_rank(
    db: AsyncSession,
    ranked: list[dict[str, Any]],
) -> ConfigOrderWorkspaceOut:
    """Update ping statistics and ISP maps while retaining saved order and hides."""
    from app.services.ping_category_order import arrange_by_category_slots

    workspace = await list_workspace(db)
    current = list(workspace.items)

    score: dict[tuple[str, int, str], float] = {}
    score_weight: dict[tuple[str, int, str], int] = {}
    downloads: dict[tuple[str, int, str], float] = {}
    uploads: dict[tuple[str, int, str], float] = {}
    packet_loss: dict[tuple[str, int, str], float] = {}
    jitters: dict[tuple[str, int, str], float] = {}
    stabilities: dict[tuple[str, int, str], float] = {}
    uptimes: dict[tuple[str, int, str], float] = {}
    devices: dict[tuple[str, int, str], int] = {}
    labels: dict[tuple[str, int, str], str] = {}
    # Per-ISP ping averages from hub operator_pings
    op_scores: dict[str, dict[tuple[str, int, str], float]] = {
        op: {} for op in _KNOWN_PING_OPS
    }
    # host:port → best exact key (fallback when match_host differs app↔panel)
    by_host_port: dict[tuple[str, int], tuple[str, int, str]] = {}

    def _remember_hp(key: tuple[str, int, str]) -> None:
        hp = (key[0], key[1])
        prev = by_host_port.get(hp)
        if prev is None:
            by_host_port[hp] = key
            return
        # Prefer non-empty match; else keep first
        if not prev[2] and key[2]:
            by_host_port[hp] = key

    def _resolve_key(host: str, port: int, match: str) -> tuple[str, int, str] | None:
        exact = _fp_key(host, port, match or "")
        if exact in score:
            return exact
        empty = _fp_key(host, port, "")
        if empty in score:
            return empty
        return by_host_port.get((host, port))

    for raw in ranked:
        try:
            host = str(raw.get("host") or "")
            port = int(raw.get("port") or 0)
            match = str(raw.get("match_host") or "")
            avg = float(raw.get("avg_ping") if raw.get("avg_ping") is not None else -1)
            dl = float(raw.get("download_kbps") or 0)
            ul = float(raw.get("upload_kbps") or 0)
            has_pkt = bool(raw.get("has_packet_loss"))
            try:
                pkt = float(raw.get("packet_loss_pct")) if raw.get("packet_loss_pct") is not None else -1.0
            except (TypeError, ValueError):
                pkt = -1.0
            if has_pkt and pkt < 0:
                pkt = 0.0
            if not has_pkt and pkt >= 0:
                has_pkt = True
            try:
                jit = float(raw.get("jitter_ms")) if raw.get("jitter_ms") is not None else -1.0
            except (TypeError, ValueError):
                jit = -1.0
            try:
                stab = (
                    float(raw.get("stability_pct"))
                    if raw.get("stability_pct") is not None
                    else -1.0
                )
            except (TypeError, ValueError):
                stab = -1.0
            try:
                up = (
                    float(raw.get("uptime_pct"))
                    if raw.get("uptime_pct") is not None
                    else -1.0
                )
            except (TypeError, ValueError):
                up = -1.0
            dcount = int(raw.get("device_count") or 0)
        except (TypeError, ValueError):
            continue
        norm = try_normalize_endpoint(host, port, match)
        if not norm:
            continue
        key = _fp_key(*norm)
        label = _normalize_label(raw.get("label"))
        if label and key not in labels:
            labels[key] = label

        speed_ok = dl > 0 or ul > 0
        packet_ok = has_pkt and 0 <= pkt < 100
        stab_ok = stab > 0
        up_ok = up > 0
        # Failures are ignored for ordering — never scored, never hidden
        if not (avg > 0 or speed_ok or packet_ok or stab_ok or up_ok):
            continue

        w = max(int(dcount or 0), 1)
        if avg > 0:
            if key not in score or float(score.get(key) or 0) <= 0:
                score[key] = avg
                score_weight[key] = w
            else:
                # Weighted average across devices / operators (not min-ping).
                w0 = max(int(score_weight.get(key) or 1), 1)
                score[key] = (float(score[key]) * w0 + avg * w) / float(w0 + w)
                score_weight[key] = w0 + w
            devices[key] = max(devices.get(key, 0), w)
        else:
            # Speed/packet-only success (no ping) — keep in score for ordering
            if key not in score:
                score[key] = 0.0
                score_weight[key] = w
            devices[key] = max(devices.get(key, 0), w)
        if dl > 0 and dl > downloads.get(key, 0):
            downloads[key] = dl
        if ul > 0 and ul > uploads.get(key, 0):
            uploads[key] = ul
        if has_pkt and 0 <= pkt <= 100:
            prev_pkt = packet_loss.get(key)
            if prev_pkt is None or pkt < prev_pkt:
                packet_loss[key] = pkt
        if jit >= 0:
            prev_jit = jitters.get(key)
            if prev_jit is None or jit < prev_jit:
                jitters[key] = jit
        if stab >= 0:
            prev_stab = stabilities.get(key)
            if prev_stab is None or stab > prev_stab:
                stabilities[key] = stab
        if up >= 0:
            prev_up = uptimes.get(key)
            if prev_up is None or up > prev_up:
                uptimes[key] = up
        # Also index empty-match alias so panel rows without SNI still hit
        empty_key = _fp_key(key[0], key[1], "")
        if empty_key not in score:
            score[empty_key] = score[key]
            score_weight[empty_key] = score_weight.get(key, 1)
            devices[empty_key] = devices.get(key, 1)
            if key in downloads:
                downloads[empty_key] = downloads[key]
            if key in uploads:
                uploads[empty_key] = uploads[key]
            if key in packet_loss:
                packet_loss[empty_key] = packet_loss[key]
            if key in jitters:
                jitters[empty_key] = jitters[key]
            if key in stabilities:
                stabilities[empty_key] = stabilities[key]
            if key in uptimes:
                uptimes[empty_key] = uptimes[key]
        _remember_hp(key)

        # Per-operator samples (irancell / mci / rightel) for ISP-ordered subs
        op_raw = raw.get("operator_pings") or raw.get("operators") or []
        if isinstance(op_raw, list):
            for item in op_raw:
                if not isinstance(item, dict):
                    continue
                op = to_ping_operator(
                    str(item.get("operator") or item.get("op") or "")
                )
                if not op:
                    continue
                try:
                    ping = float(
                        item.get("ping_ms")
                        if item.get("ping_ms") is not None
                        else item.get("avg_ping")
                        if item.get("avg_ping") is not None
                        else -1
                    )
                except (TypeError, ValueError):
                    ping = -1.0
                has = bool(item.get("has_sample", ping > 0))
                if not has or ping <= 0:
                    continue
                bucket = op_scores.setdefault(op, {})
                prev = bucket.get(key)
                if prev is None or ping < prev:
                    bucket[key] = ping
                empty_op = _fp_key(key[0], key[1], "")
                if empty_op not in bucket:
                    bucket[empty_op] = ping

    if not current:
        return await list_workspace(db)

    item_score_key: dict[int, tuple[str, int, str]] = {}
    for it in current:
        resolved = _resolve_key(it.host, int(it.port), it.match_host or "")
        if resolved is not None:
            item_score_key[id(it)] = resolved

    def _sk(it: ConfigOrderItemOut) -> tuple[str, int, str]:
        return item_score_key.get(id(it)) or _fp_key(
            it.host, int(it.port), it.match_host or ""
        )

    scored_n = sum(1 for it in current if _sk(it) in score)

    # Ping reports update scores. The saved fallback order is changed only by
    # the admin's explicitly saving a new order.
    saved_rows = list((await db.scalars(select(ConfigLinkOrder))).all())
    saved_by_key = {
        key for row in saved_rows
        if (key := try_normalize_endpoint(row.host, int(row.port), row.match_host or "")) is not None
    }
    for item in current:
        hit = _sk(item)
        if hit not in score:
            continue
        key = _fp_key(item.host, int(item.port), item.match_host or "")
        row = saved_by_key.get(key)
        if row is not None:
            row.avg_ping = float(score[hit])
            row.device_count = int(devices.get(hit) or 1)
    await db.commit()
    await refresh_cache(db)
    with _lock:
        for item in current:
            hit = _sk(item)
            if hit in score:
                _ping_avg[_fp_key(item.host, int(item.port), item.match_host or "")] = float(score[hit])
                item.avg_ping = float(score[hit])
                item.device_count = int(devices.get(hit) or 1)
    logger.info("apply_ping_rank scores=%s; saved order unchanged", scored_n)

    # Build / refresh per-ISP order maps (even when manual_lock keeps drag order).
    # Used by /sub so Irancell vs MCI get different rankings inside category slots.
    try:
        op_order_maps: dict[str, dict[tuple[str, int, str], int]] = {}
        ws_items = list(workspace.items)

        def _item_key(it: ConfigOrderItemOut) -> tuple[str, int, str]:
            try:
                return _fp_key(
                    normalize_host(it.host),
                    int(it.port),
                    normalize_match_host(it.match_host or ""),
                )
            except (ValueError, TypeError):
                return _fp_key(str(it.host or ""), int(it.port or 0), it.match_host or "")

        for op, op_score in op_scores.items():
            if not op_score:
                continue
            scored_op = sum(1 for v in op_score.values() if v and float(v) > 0)
            if scored_op < _OP_MAP_MIN_SCORED:
                continue

            def _op_avg(
                it: ConfigOrderItemOut, _score: dict = op_score
            ) -> float:
                key = _item_key(it)
                if key in _score and float(_score[key]) > 0:
                    return float(_score[key])
                empty = _fp_key(key[0], key[1], "")
                if empty in _score and float(_score[empty]) > 0:
                    return float(_score[empty])
                return 1e18

            arranged_op = arrange_by_category_slots(
                ws_items,
                avg_of=_op_avg,
                label_of=lambda it: it.label or "",
                category_of=lambda it: getattr(it, "category_name", None) or "",
                cost_of=lambda it: getattr(it, "usage_cost", None),
                panel_of=lambda it: getattr(it, "panel_names", None) or (),
            )
            idx_map: dict[tuple[str, int, str], int] = {}
            for i, it in enumerate(arranged_op):
                key = _item_key(it)
                if key not in idx_map:
                    idx_map[key] = i
            op_order_maps[op] = idx_map

        # Keep previous maps for operators missing from this cycle (partial hub push)
        with _lock:
            merged_ping = {
                op: dict(mp) for op, mp in _operator_ping.items() if op in _KNOWN_PING_OPS
            }
            merged_order = {
                op: dict(mp)
                for op, mp in _operator_order_idx.items()
                if op in _KNOWN_PING_OPS
            }
        for op, mp in op_scores.items():
            if mp:
                merged_ping[op] = dict(mp)
        for op, mp in op_order_maps.items():
            if mp:
                merged_order[op] = dict(mp)
        _apply_operator_maps(merged_ping, merged_order)
        logger.info(
            "apply_ping_rank op_maps=%s scored_ops=%s",
            {
                op: len(mp)
                for op, mp in merged_order.items()
            },
            {op: len(mp) for op, mp in merged_ping.items()},
        )
    except Exception:  # noqa: BLE001
        logger.exception("per-operator ping maps failed after ping-rank")

    # Panel analytics: attribute this test cycle to each panel
    try:
        from app.services.panel_analytics import record_ping_rank_for_panels

        await record_ping_rank_for_panels(
            db, ranked, workspace_items=list(workspace.items)
        )
        await db.commit()
    except Exception:  # noqa: BLE001
        logger.exception("panel test analytics after ping-rank failed")
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass
    return workspace


async def seed_order_kind_from_folders_once(db: AsyncSession) -> int:
    """One-shot: copy folder name → group.order_kind when still default other.

    Only maps شناخته‌شده‌ها (مستقیم/تانل/گیمینگ). Manual order_kind wins afterward.
    Flag: ``data/seed_order_kind_v155``.
    """
    from pathlib import Path

    from app.models.group import Group, GroupCategory
    from app.services.ping_category_order import normalize_order_kind

    data_dir = Path(__file__).resolve().parents[3] / "data"
    flag = data_dir / "seed_order_kind_v155"
    if flag.exists():
        return 0
    try:
        cat_names: dict[int, str] = {}
        c_rows = await db.execute(select(GroupCategory.id, GroupCategory.name))
        for cid, cname in c_rows.all():
            if cid is not None and cname:
                cat_names[int(cid)] = str(cname).strip()
        result = await db.execute(select(Group))
        groups = list(result.scalars().all())
        n = 0
        for g in groups:
            current = normalize_order_kind(getattr(g, "order_kind", None) or "other")
            if current != "other":
                continue
            cid = getattr(g, "category_id", None)
            if cid is None:
                continue
            guessed = normalize_order_kind(cat_names.get(int(cid), ""))
            if guessed == "other":
                continue
            g.order_kind = guessed
            n += 1
        if n:
            await db.commit()
        data_dir.mkdir(parents=True, exist_ok=True)
        flag.write_text(f"seeded={n}\n", encoding="utf-8")
        logger.info("seed_order_kind_v155 seeded=%s", n)
        return n
    except Exception as exc:  # noqa: BLE001
        logger.warning("seed_order_kind_v155 failed: %s", exc)
        return 0


async def relayout_order_from_stored(db: AsyncSession) -> int:
    """Re-apply 60/18/2 layout for ALL fingerprints via group.order_kind/cost.

    Ping only ranks inside a slot — missing ping no longer pushes a config
    out of its مستقیم/تانل/گیمینگ window.
    Skipped while manual-lock is on so admin drag order stays frozen.
    """
    from app.services.ping_category_order import arrange_by_category_slots

    if is_manual_order_locked():
        logger.info("relayout_order_from_stored skipped (manual_lock)")
        return 0

    try:
        workspace = await list_workspace(db)
    except Exception as exc:  # noqa: BLE001
        logger.warning("relayout list failed: %s", exc)
        return 0
    current = list(workspace.items)
    if not current:
        return 0

    ping_by_key: dict[tuple[str, int, str], tuple[float, int | None]] = {}
    for it in current:
        try:
            key = _fp_key(
                normalize_host(it.host),
                int(it.port),
                normalize_match_host(it.match_host or ""),
            )
        except (ValueError, TypeError):
            continue
        avg = getattr(it, "avg_ping", None)
        try:
            avg_f = float(avg) if avg is not None else None
        except (TypeError, ValueError):
            avg_f = None
        if avg_f is None:
            continue
        dcount = getattr(it, "device_count", None)
        try:
            dcount_i = int(dcount) if dcount is not None else None
        except (TypeError, ValueError):
            dcount_i = None
        ping_by_key[key] = (avg_f, dcount_i)

    def _avg(it: ConfigOrderItemOut) -> float:
        try:
            v = float(getattr(it, "avg_ping", None) or -1)
        except (TypeError, ValueError):
            v = -1.0
        return v if v > 0 else 1e18

    arranged = arrange_by_category_slots(
        current,
        avg_of=_avg,
        label_of=lambda it: it.label or "",
        device_of=lambda it: getattr(it, "device_count", None) or 1,
        category_of=lambda it: getattr(it, "category_name", None) or "",
        cost_of=lambda it: getattr(it, "usage_cost", None),
        panel_of=lambda it: getattr(it, "panel_names", None) or (),
    )
    ordered = list(arranged)
    payload = [
        ConfigOrderItemIn(
            host=it.host,
            port=int(it.port),
            match_host=it.match_host or "",
            label=it.label,
        )
        for it in ordered
    ]
    await save_order(db, payload)

    result = await db.execute(select(ConfigLinkOrder))
    rows = list(result.scalars().all())
    restored = 0
    for row in rows:
        try:
            key = _fp_key(
                normalize_host(row.host),
                int(row.port),
                normalize_match_host(row.match_host or ""),
            )
        except (ValueError, TypeError):
            continue
        meta = ping_by_key.get(key)
        if meta is None:
            continue
        row.avg_ping = float(meta[0])
        if meta[1] is not None:
            row.device_count = int(meta[1])
        restored += 1
    await db.commit()
    await refresh_cache(db)
    logger.info(
        "relayout_order_from_stored ordered=%s restored_pings=%s",
        len(payload),
        restored,
    )
    return len(payload)


async def relayout_order_slots_once(db: AsyncSession) -> int:
    """One-shot after order_kind: re-layout with explicit group kinds.

    Flag: ``data/relayout_slots_v161`` (re-run when slot rules change).
    """
    from pathlib import Path

    data_dir = Path(__file__).resolve().parents[3] / "data"
    flag = data_dir / "relayout_slots_v161"
    if flag.exists():
        return 0
    n = await relayout_order_from_stored(db)
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        flag.write_text(f"n={n}\n", encoding="utf-8")
    except OSError:
        pass
    return n


async def save_order(db: AsyncSession, items: list[ConfigOrderItemIn]) -> ConfigOrderWorkspaceOut:
    """Replace the full global order list.

    Invalid fingerprints are skipped (never abort the whole reorder) so one
    odd host cannot block saving the rest — order still applies to all subs.
    Preserves existing avg_ping / device_count so a drag-save does not wipe
    multi-device scores needed for auto sub ranking.
    """
    # Snapshot scores before wipe
    prev_meta: dict[tuple[str, int, str], tuple[float | None, int | None]] = {}
    try:
        old_rows = list((await db.execute(select(ConfigLinkOrder))).scalars().all())
        for row in old_rows:
            try:
                key = _fp_key(
                    normalize_host(row.host),
                    int(row.port),
                    normalize_match_host(row.match_host or ""),
                )
            except (ValueError, TypeError):
                continue
            avg = getattr(row, "avg_ping", None)
            dcount = getattr(row, "device_count", None)
            try:
                avg_f = float(avg) if avg is not None else None
            except (TypeError, ValueError):
                avg_f = None
            try:
                d_i = int(dcount) if dcount is not None else None
            except (TypeError, ValueError):
                d_i = None
            prev_meta[key] = (avg_f, d_i)
    except Exception:  # noqa: BLE001
        logger.debug("save_order prev ping snapshot failed", exc_info=True)

    await db.execute(delete(ConfigLinkOrder))
    await db.flush()

    seen: set[tuple[str, int, str]] = set()
    saved = 0
    skipped = 0
    for i, raw in enumerate(items):
        norm = try_normalize_endpoint(raw.host, int(raw.port), raw.match_host or "")
        if not norm:
            skipped += 1
            logger.warning(
                "skip invalid order item host=%r port=%r match=%r",
                raw.host,
                raw.port,
                raw.match_host,
            )
            continue
        host, port, match = norm
        key = _fp_key(host, port, match)
        if key in seen:
            continue
        seen.add(key)
        meta = prev_meta.get(key) or (None, None)
        db.add(
            ConfigLinkOrder(
                host=host,
                port=port,
                match_host=match,
                sort_order=saved,
                label=_normalize_label(raw.label),
                avg_ping=meta[0],
                device_count=meta[1],
            )
        )
        saved += 1
    if saved == 0 and items:
        raise ValueError("هیچ دامنه معتبری برای ذخیره ترتیب نبود")
    await db.commit()
    await refresh_cache(db)
    publish_saved_order()
    if skipped:
        logger.info("config order saved=%s skipped=%s", saved, skipped)
    return await list_workspace(db)


async def reconcile_order_with_sample(db: AsyncSession) -> int:
    """Append newly discovered sample routes without removing saved positions."""
    samples = await _sample_fingerprints(db)
    saved = list((await db.scalars(select(ConfigLinkOrder))).all())
    existing = {
        key for row in saved
        if (key := try_normalize_endpoint(row.host, int(row.port), row.match_host or "")) is not None
    }
    position = max((row.sort_order for row in saved), default=-1) + 1
    appended = 0
    for key, sample in samples.items():
        if key in existing:
            continue
        db.add(ConfigLinkOrder(
            host=sample["host"],
            port=int(sample["port"]),
            match_host=sample.get("match_host") or "",
            sort_order=position + appended,
            label=_normalize_label(sample.get("label")),
        ))
        appended += 1
    await db.commit()
    await refresh_cache(db)
    publish_saved_order()
    return len(saved) + appended


def _dedupe_order_sample_targets(
    targets: list[tuple[Panel, dict, int]],
) -> list[tuple[Panel, dict, int]]:
    """Unique panels only — used for panel-level status rows, not create targets."""
    out: list[tuple[Panel, dict, int]] = []
    seen: set[int] = set()
    for panel, cfg, gid in targets:
        pid = int(getattr(panel, "id", 0) or 0)
        if not pid or pid in seen:
            continue
        seen.add(pid)
        out.append((panel, cfg, gid))
    return out


async def _order_sample_gap_ids(user_id: int) -> list[int]:
    """Pending/error/empty-link account ids that still need worker create/heal."""
    from app.core.database import AsyncSessionLocal

    async with AsyncSessionLocal() as sdb:
        rows = (
            await sdb.execute(
                select(PanelAccount.id, PanelAccount.status, PanelAccount.links).where(
                    PanelAccount.user_id == int(user_id),
                    PanelAccount.status.in_(
                        (
                            PanelAccountStatus.pending,
                            PanelAccountStatus.error,
                            PanelAccountStatus.active,
                        )
                    ),
                )
            )
        ).all()
        await sdb.rollback()
    out: list[int] = []
    for aid, st, links in rows:
        st_s = getattr(st, "value", st)
        share_n = sum(1 for x in (links or []) if x and is_share_link(str(x)))
        if st_s in ("pending", "error", PanelAccountStatus.pending.value, PanelAccountStatus.error.value):
            out.append(int(aid))
        elif share_n <= 0:
            out.append(int(aid))
    return out


async def create_or_refresh_samples(
    db: AsyncSession, *, force_wipe: bool = False
) -> dict:
    """Ensure order-sample inventory on every sales group×panel via workers.

    Default is a soft refresh: keep healthy remotes/links, only create missing
    targets and heal pending/error/empty rows. Full remote wipe only when
    ``force_wipe`` or there is no usable sample yet — wipe+recreate was making
    the Config Order page hang for minutes and leave gaps (e.g. 166 mid-build).
    """
    import time as _time

    from app.core.database import AsyncSessionLocal, release_db_txn

    t0 = _time.monotonic()
    # Soft refresh usually finishes in tens of seconds; wipe path needs more.
    budget_s = 250.0 if force_wipe else 120.0

    def _left() -> float:
        return max(0.5, budget_s - (_time.monotonic() - t0))

    group_ids = await _all_enabled_group_ids(db)
    targets = await _resolve_order_sample_targets(db)
    if not targets:
        raise ValueError("هیچ پنل فعالی در گروه‌های فروش ثبت نشده است")
    panel_targets = _dedupe_order_sample_targets(targets)

    user = await _ensure_order_sample_user(db)
    await _sync_order_sample_groups(db, user, group_ids)

    # Decide wipe: forced, or zero usable share links on the probe user.
    live_share_n = 0
    existing_keys: set[tuple[int, int]] = set()
    for acc in list(user.panel_accounts or []):
        st = getattr(acc.status, "value", acc.status)
        if st in (PanelAccountStatus.deleted.value, "deleted"):
            continue
        existing_keys.add((int(acc.panel_id), int(getattr(acc, "group_id", 0) or 0)))
        live_share_n += sum(
            1 for x in (acc.links or []) if x and is_share_link(str(x))
        )
    do_wipe = bool(force_wipe or live_share_n <= 0)
    logger.info(
        "order-sample start groups=%s targets=%s panels=%s wipe=%s live_shares=%s",
        len(group_ids),
        len(targets),
        len(panel_targets),
        do_wipe,
        live_share_n,
    )

    if do_wipe:
        await _wipe_order_sample_on_remotes(db, user, targets)
        user = await _get_order_sample_user(db) or user
        await _sync_order_sample_groups(db, user, group_ids)
        existing_keys.clear()

    # Rebecca: unique remote names only for *new* accounts (soft-delete ghosts).
    for panel, _cfg, gid in targets:
        if getattr(panel, "type", None) != PanelType.rebecca:
            continue
        key = (int(panel.id), int(gid) if gid else 0)
        if key in existing_keys:
            continue
        db.add(
            PanelAccount(
                user_id=user.id,
                panel_id=panel.id,
                group_id=int(gid) if gid else None,
                status=PanelAccountStatus.pending,
                remote_username=f"astra_o{secrets.token_hex(5)}"[:32],
            )
        )
        existing_keys.add(key)
    await db.flush()
    await orchestrator.ensure_pending_panel_accounts(db, [user], targets)

    # Re-queue broken rows so workers retry without a full wipe.
    uid = int(user.id)
    requeued = 0
    rows = (
        await db.execute(
            select(PanelAccount).where(
                PanelAccount.user_id == uid,
                PanelAccount.status.in_(
                    (
                        PanelAccountStatus.pending,
                        PanelAccountStatus.error,
                        PanelAccountStatus.active,
                    )
                ),
            )
        )
    ).scalars().all()
    for acc in rows:
        st = getattr(acc.status, "value", acc.status)
        share_n = sum(1 for x in (acc.links or []) if x and is_share_link(str(x)))
        if st in (
            PanelAccountStatus.pending.value,
            PanelAccountStatus.error.value,
            "pending",
            "error",
        ) or share_n <= 0:
            if st != PanelAccountStatus.pending.value and st != "pending":
                acc.status = PanelAccountStatus.pending
                acc.error_message = None
                requeued += 1
    await db.commit()

    pending_ids = list(dict.fromkeys(await _order_sample_gap_ids(uid)))

    try:
        await release_db_txn(db)
    except Exception:  # noqa: BLE001
        pass

    try:
        from app.core.panel_circuit import clear_panel_circuit

        for panel, _c, _g in panel_targets:
            clear_panel_circuit(int(panel.id))
    except Exception:  # noqa: BLE001
        pass

    # Fan-out through workers — wait for the first wave, then drain gaps.
    tasks = orchestrator.start_account_provisions(pending_ids) if pending_ids else []
    if tasks:
        # Soft path: don't burn the whole budget on the first wait.
        wait_s = min(_left() - 25.0, 90.0 if do_wipe else 45.0)
        wait_s = max(8.0, wait_s)
        done, still = await asyncio.wait(tasks, timeout=wait_s)
        logger.info(
            "order-sample provision queued=%s done=%s bg=%s requeued=%s wipe=%s left=%.1f",
            len(pending_ids),
            len(done),
            len(still),
            requeued,
            do_wipe,
            _left(),
        )

    # Drain until every live account has share links (or budget for final steps).
    drain_floor = 20.0 if do_wipe else 12.0
    drain_rounds = 0
    while _left() > drain_floor:
        gaps = await _order_sample_gap_ids(uid)
        if not gaps:
            break
        drain_rounds += 1
        try:
            orchestrator.start_account_provisions(gaps)
        except Exception:  # noqa: BLE001
            pass
        try:
            await orchestrator.heal_user_coverage_pool_safe(
                uid,
                wait=min(18.0, max(5.0, _left() - drain_floor)),
                include_empty_links=True,
            )
        except Exception:  # noqa: BLE001
            logger.debug("order-sample heal round failed", exc_info=True)
        if _left() > drain_floor + 8.0:
            try:
                await asyncio.wait_for(
                    orchestrator.hydrate_share_links_pool_safe(uid),
                    timeout=min(15.0, _left() - drain_floor),
                )
            except Exception:  # noqa: BLE001
                logger.debug("order-sample hydrate round failed", exc_info=True)
        logger.info(
            "order-sample drain round=%s gaps=%s left=%.1f",
            drain_rounds,
            len(gaps),
            _left(),
        )
        if drain_rounds >= (12 if do_wipe else 8):
            break
        await asyncio.sleep(0.8 if not do_wipe else 1.2)

    # Final hydrate pass.
    if _left() > 8.0:
        try:
            await asyncio.wait_for(
                orchestrator.hydrate_share_links_pool_safe(uid),
                timeout=min(20.0, _left() - 5.0),
            )
        except Exception:  # noqa: BLE001
            logger.debug("order-sample final hydrate skipped", exc_info=True)

    # Astra outbounds: one parallel merge pass.
    if _left() >= 6.0:
        try:
            from app.services import astra_node as astra_node_svc

            astra_uniq: list[Panel] = []
            seen_a: set[int] = set()
            for p, _c, _g in panel_targets:
                if getattr(p, "type", None) != PanelType.astra:
                    continue
                if int(p.id) in seen_a:
                    continue
                seen_a.add(int(p.id))
                astra_uniq.append(p)

            async with AsyncSessionLocal() as sdb:
                user = await _get_order_sample_user(sdb)
                if user and astra_uniq:
                    email_by_panel: dict[int, str] = {}
                    for acc in user.panel_accounts or []:
                        pid = int(acc.panel_id)
                        rn = (acc.remote_username or "").strip()
                        if rn and pid not in email_by_panel:
                            email_by_panel[pid] = rn

                    async def _merge_one(panel: Panel) -> None:
                        email = email_by_panel.get(int(panel.id)) or user.username
                        try:
                            _c, links, _u = await astra_node_svc.client_usage_and_links(
                                sdb, panel, email
                            )
                        except Exception:  # noqa: BLE001
                            return
                        shares = [
                            str(x).strip()
                            for x in (links or [])
                            if x and is_share_link(str(x))
                        ]
                        if not shares:
                            return
                        for acc in user.panel_accounts or []:
                            if int(acc.panel_id) != int(panel.id):
                                continue
                            have = {
                                str(x).strip()
                                for x in (acc.links or [])
                                if x and is_share_link(str(x))
                            }
                            merged = list(have)
                            for lk in shares:
                                if lk not in have:
                                    merged.append(lk)
                            acc.links = merged
                            if acc.status != PanelAccountStatus.active:
                                acc.status = PanelAccountStatus.active
                                acc.error_message = None

                    await asyncio.wait_for(
                        asyncio.gather(
                            *[_merge_one(p) for p in astra_uniq],
                            return_exceptions=True,
                        ),
                        timeout=min(16.0, _left()),
                    )
                    await sdb.commit()
        except Exception:  # noqa: BLE001
            logger.warning("order-sample astra merge failed", exc_info=True)

    async with AsyncSessionLocal() as sdb:
        ordered_n = await reconcile_order_with_sample(sdb)
        user = await _get_order_sample_user(sdb)
        fps = await _sample_fingerprints(sdb)
        link_count = len(fps)

        rows: list[dict[str, Any]] = []
        ok_count = 0
        fail_count = 0
        by_panel: dict[int, list[PanelAccount]] = {}
        if user is not None:
            for acc in user.panel_accounts or []:
                by_panel.setdefault(int(acc.panel_id), []).append(acc)

        for panel, _cfg, _gid in panel_targets:
            accs = by_panel.get(int(panel.id)) or []
            n_links = sum(
                sum(1 for x in (a.links or []) if x and is_share_link(str(x)))
                for a in accs
            )
            pending_n = sum(
                1
                for a in accs
                if getattr(a.status, "value", a.status)
                in (
                    PanelAccountStatus.pending.value,
                    PanelAccountStatus.error.value,
                    "pending",
                    "error",
                )
            )
            any_active = any(
                getattr(a.status, "value", a.status)
                in (PanelAccountStatus.active.value, "active")
                for a in accs
            )
            soft_ok = bool(accs and any_active and n_links > 0)
            if soft_ok:
                ok_count += 1
            else:
                fail_count += 1
            err = None
            if not soft_ok or pending_n:
                err = next(
                    (
                        (a.error_message or "").strip()
                        for a in accs
                        if (a.error_message or "").strip()
                    ),
                    None,
                )
                if not err:
                    if pending_n and soft_ok:
                        err = f"{pending_n} اکانت هنوز بدون لینک/pending"
                    elif pending_n:
                        err = "ساخت ناتمام (pending)"
                    elif accs and any_active:
                        err = "بدون لینک share"
                    else:
                        err = "ساخت ناموفق"
            rows.append(
                {
                    "panel_id": int(panel.id),
                    "panel_name": panel.name,
                    "ok": bool(soft_ok),
                    "links_count": n_links,
                    "accounts": len(accs),
                    "pending": pending_n,
                    "error": err,
                }
            )

        leftover = await _order_sample_gap_ids(uid)
        if leftover:
            try:
                orchestrator.start_account_provisions(leftover)
            except Exception:  # noqa: BLE001
                pass

        elapsed_ms = int((_time.monotonic() - t0) * 1000)
        logger.info(
            "order-sample done panels=%s ok=%s fail=%s targets=%s links=%s "
            "gaps_left=%s drain_rounds=%s wipe=%s ms=%s",
            len(panel_targets),
            ok_count,
            fail_count,
            len(targets),
            link_count,
            len(leftover),
            drain_rounds,
            do_wipe,
            elapsed_ms,
        )
        return {
            "ok_count": ok_count,
            "fail_count": fail_count,
            "panels_count": len(panel_targets),
            "targets_count": len(targets),
            "groups_count": len(group_ids),
            "links_count": link_count,
            "ordered_count": ordered_n,
            "gaps_left": len(leftover),
            "drain_rounds": drain_rounds,
            "wiped": bool(do_wipe),
            "elapsed_ms": elapsed_ms,
            "sample_username": ORDER_SAMPLE_USERNAME,
            "panels": rows,
        }
