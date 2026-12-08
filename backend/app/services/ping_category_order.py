"""Category + quality-aware sub order.

Layout (every config participates — ping only ranks inside a slot):
  1) up to 60 مستقیم — sorted by usage_cost↑ then quality
  2) up to 18 تانل — sorted by usage_cost↑ then quality
  3) up to 2 گیمینگ — sorted by usage_cost↑ then quality
  4) up to 20 leftover — from remaining configs NOT already in the sub
     (best pool, randomly sampled each build so Update rotates)

Missing buckets shrink cleanly: 5 direct + only tunnels → 5 + 18 + 0 + 20.
Category comes ONLY from group.order_kind — never from remark text.
"""

from __future__ import annotations

import random
from typing import Any, Callable, TypeVar

T = TypeVar("T")

DIRECT_SLOT = 60
TUNNEL_SLOT = 18
GAMING_SLOT = 2
LEFTOVER_SLOT = 20
# Hard cap for normal user subscription feed (probe/app gets uncapped)
SUB_MAX_CONFIGS = DIRECT_SLOT + TUNNEL_SLOT + GAMING_SLOT + LEFTOVER_SLOT  # 100

# Back-compat aliases (older callers / tests)
TUNNEL_PER_COST = TUNNEL_SLOT
TUNNEL_BUDGET = TUNNEL_SLOT

ORDER_KINDS = ("direct", "tunnel", "gaming", "other")

# Accept canonical keys + Persian (and a few Latin) aliases from admin UI / legacy
_KIND_ALIASES: dict[str, str] = {
    "direct": "direct",
    "مستقیم": "direct",
    "mostaghim": "direct",
    "tunnel": "tunnel",
    "تانل": "tunnel",
    "تونل": "tunnel",
    "gaming": "gaming",
    "گیمینگ": "gaming",
    "گیم": "gaming",
    "game": "gaming",
    "other": "other",
    "دیگر": "other",
    "سایر": "other",
    "": "other",
}


def normalize_order_kind(raw: str | None) -> str:
    """Map admin value → canonical order_kind. Unknown → other."""
    t = " ".join(str(raw or "").split()).strip().lower()
    if t in _KIND_ALIASES:
        return _KIND_ALIASES[t]
    low = t.lower()
    if low in ORDER_KINDS:
        return low
    return "other"


def detect_category(label: str | None) -> str:
    """Backward-compat wrapper — same as normalize_order_kind (no remark guessing)."""
    return normalize_order_kind(label)


def _cost_key(raw: Any) -> float:
    """Ascending cost; missing cost sorts after numbered ones."""
    try:
        if raw is None or str(raw).strip() == "":
            return 10**9
        return float(raw)
    except (TypeError, ValueError):
        return 10**9


def arrange_by_category_slots(
    items: list[T],
    *,
    avg_of: Callable[[T], Any],
    label_of: Callable[[T], Any],
    device_of: Callable[[T], Any] | None = None,
    download_of: Callable[[T], Any] | None = None,
    upload_of: Callable[[T], Any] | None = None,
    packet_of: Callable[[T], Any] | None = None,
    jitter_of: Callable[[T], Any] | None = None,
    stability_of: Callable[[T], Any] | None = None,
    uptime_of: Callable[[T], Any] | None = None,
    category_of: Callable[[T], Any] | None = None,
    cost_of: Callable[[T], Any] | None = None,
    direct_slot: int = DIRECT_SLOT,
    tunnel_slot: int = TUNNEL_SLOT,
    gaming_slot: int = GAMING_SLOT,
    leftover_slot: int = LEFTOVER_SLOT,
    leftover_random: bool = False,
    leftover_pool_factor: int = 8,
    leftover_avoid: set[str] | frozenset[str] | None = None,
    leftover_id_of: Callable[[T], str] | None = None,
    # Deprecated kwargs kept so old call sites don't break
    tunnel_per_cost: int | None = None,
    tunnel_budget: int | None = None,
) -> list[T]:
    """Sort items into category slots then leftover by quality.

    ``category_of`` must return group.order_kind (or alias). Labels are ignored.
    Empty buckets simply contribute zero rows — never steal from another kind.

    When ``leftover_random`` is True, the last N slots are a random sample from
    the best leftover pool (configs not already picked in direct/tunnel/gaming),
    so each subscription Update can rotate the tail without touching the head.
    ``leftover_avoid`` = ids from the previous tail — prefer configs that were
    NOT in the last Update so the user actually sees new links.
    """
    # Honor legacy tunnel_budget/tunnel_per_cost if a caller still passes them
    # without tunnel_slot — treat as a flat tunnel window size.
    if tunnel_slot == TUNNEL_SLOT and tunnel_budget is not None:
        try:
            tunnel_slot = max(0, int(tunnel_budget))
        except (TypeError, ValueError):
            pass
    elif tunnel_slot == TUNNEL_SLOT and tunnel_per_cost is not None:
        try:
            tunnel_slot = max(0, int(tunnel_per_cost))
        except (TypeError, ValueError):
            pass

    def _num(call: Callable[[T], Any] | None, it: T, default: float = 0.0) -> float:
        if call is None:
            return default
        try:
            return float(call(it) or 0)
        except (TypeError, ValueError):
            return default

    def _loss(it: T) -> float:
        if packet_of is None:
            return 101.0
        try:
            v = float(packet_of(it))
        except (TypeError, ValueError):
            return 101.0
        if v < 0:
            return 101.0
        return v

    def _cat(it: T) -> str:
        if category_of is None:
            return "other"
        try:
            raw = category_of(it)
        except Exception:  # noqa: BLE001
            raw = None
        return normalize_order_kind(str(raw or ""))

    def _cost(it: T) -> int:
        if cost_of is None:
            return 10**9
        try:
            return _cost_key(cost_of(it))
        except Exception:  # noqa: BLE001
            return 10**9

    def quality_key(it: T) -> tuple:
        try:
            avg = float(avg_of(it))
        except (TypeError, ValueError):
            avg = -1.0
        # Scored first; missing/failed ping sorts last inside the same cost tier
        has_score = 0 if avg > 0 else 1
        avg_sort = avg if avg > 0 else 1e18
        dev = 1
        if device_of is not None:
            try:
                dev = int(device_of(it) or 1)
            except (TypeError, ValueError):
                dev = 1
        dl = _num(download_of, it)
        ul = _num(upload_of, it)
        loss = _loss(it)
        stab = _num(stability_of, it, default=-1.0)
        has_stab = 0 if stab >= 0 else 1
        stab_key = -stab if stab >= 0 else 0.0
        up = _num(uptime_of, it, default=-1.0)
        up_key = -(up if up >= 0 else 100.0)
        jit = _num(jitter_of, it, default=-1.0)
        jit_key = jit if jit >= 0 else 1e18
        has_metric = 0 if (dl > 0 or ul > 0 or (0 <= loss < 100) or stab >= 0 or up >= 0) else 1
        return (
            has_score,
            has_metric,
            has_stab,
            stab_key,
            up_key,
            jit_key,
            avg_sort,
            -ul,
            -dl,
            loss,
            -dev,
        )

    def segment_key(it: T) -> tuple:
        return (_cost(it),) + quality_key(it)

    buckets: dict[str, list[T]] = {
        "direct": [],
        "tunnel": [],
        "gaming": [],
        "other": [],
    }
    for it in items:
        buckets[_cat(it)].append(it)
    for cat in buckets:
        buckets[cat].sort(key=segment_key)

    picked: set[int] = set()
    head: list[T] = []

    # 1) مستقیم — up to N
    for it in buckets["direct"][: max(0, int(direct_slot))]:
        head.append(it)
        picked.add(id(it))

    # 2) تانل — up to N (cost↑ then quality; no per-cost hard split)
    for it in buckets["tunnel"][: max(0, int(tunnel_slot))]:
        if id(it) in picked:
            continue
        head.append(it)
        picked.add(id(it))

    # 3) گیمینگ — up to N
    for it in buckets["gaming"][: max(0, int(gaming_slot))]:
        if id(it) in picked:
            continue
        head.append(it)
        picked.add(id(it))

    # 4) leftover — from configs NOT already in the sub head (60+18+2).
    leftover = [it for it in items if id(it) not in picked]
    leftover.sort(key=segment_key)
    lim = max(0, int(leftover_slot))
    if lim <= 0 or not leftover:
        return head
    if not leftover_random or len(leftover) <= lim:
        return head + leftover[:lim]
    # Best pool (quality-sorted) then random sample so Update rotates.
    # Prefer links that were NOT in the previous leftover-20.
    factor = max(1, int(leftover_pool_factor or 8))
    pool_n = min(len(leftover), max(lim, lim * factor))
    pool = leftover[:pool_n]
    avoid = set(leftover_avoid or ())
    def _lid(it: T) -> str:
        if leftover_id_of is not None:
            try:
                return str(leftover_id_of(it) or "")
            except Exception:  # noqa: BLE001
                return ""
        return str(id(it))

    fresh = [it for it in pool if _lid(it) not in avoid]
    # Need enough unseen configs; otherwise mix fresh + rest of pool.
    if len(fresh) >= lim:
        sample_pool = fresh
    else:
        sample_pool = fresh + [it for it in pool if _lid(it) in avoid]
    if len(sample_pool) < lim:
        sample_pool = pool
    picked_tail = random.sample(sample_pool, lim)
    # Retry a couple times if overlap with previous tail is still very high
    if avoid and len(pool) > lim:
        best = picked_tail
        best_overlap = len({_lid(x) for x in best} & avoid)
        for _ in range(3):
            cand = random.sample(sample_pool, lim)
            ov = len({_lid(x) for x in cand} & avoid)
            if ov < best_overlap:
                best, best_overlap = cand, ov
            if best_overlap <= max(2, lim // 5):
                break
        picked_tail = best
    picked_tail.sort(key=segment_key)
    return head + picked_tail


def pick_random_leftover(
    items: list[T],
    *,
    head_n: int,
    leftover_n: int = LEFTOVER_SLOT,
    pool_factor: int = 8,
    avoid: set[str] | frozenset[str] | None = None,
    id_of: Callable[[T], str] | None = None,
) -> list[T]:
    """Keep ``head_n`` prefix; fill leftover with a rotating random sample of the rest.

    Used for ISP/manual-ordered feeds where category slots were skipped but the
    last 20 still must rotate from configs not already in the head.
    Prefer ids not in ``avoid`` (previous Update's leftover) when possible.
    """
    if leftover_n <= 0 or len(items) <= head_n:
        return list(items[: max(0, head_n + leftover_n)])
    head = list(items[:head_n])
    rest = list(items[head_n:])
    if len(rest) <= leftover_n:
        return head + rest

    def _lid(it: T) -> str:
        if id_of is not None:
            try:
                return str(id_of(it) or "")
            except Exception:  # noqa: BLE001
                return str(id(it))
        return str(id(it))

    avoid_s = set(avoid or ())
    pool_n = min(len(rest), max(leftover_n, leftover_n * max(1, int(pool_factor))))
    pool = rest[:pool_n]
    fresh = [it for it in pool if _lid(it) not in avoid_s]
    sample_pool = fresh if len(fresh) >= leftover_n else (fresh + [it for it in pool if _lid(it) in avoid_s]) or pool
    if len(sample_pool) < leftover_n:
        sample_pool = pool
    picked = random.sample(sample_pool, leftover_n)
    if avoid_s and len(pool) > leftover_n:
        best, best_ov = picked, len({_lid(x) for x in picked} & avoid_s)
        for _ in range(3):
            cand = random.sample(sample_pool, leftover_n)
            ov = len({_lid(x) for x in cand} & avoid_s)
            if ov < best_ov:
                best, best_ov = cand, ov
            if best_ov <= max(2, leftover_n // 5):
                break
        picked = best
    pos = {id(x): i for i, x in enumerate(rest)}
    picked.sort(key=lambda x: pos.get(id(x), 10**9))
    return head + picked


def arrange_rank_dicts(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    def _packet(d: dict[str, Any]) -> float:
        if d.get("has_packet_loss") or (
            d.get("packet_loss_pct") is not None
            and float(d.get("packet_loss_pct") or -1) >= 0
        ):
            try:
                return float(d.get("packet_loss_pct") or 0)
            except (TypeError, ValueError):
                return 101.0
        return 101.0

    def _jitter(d: dict[str, Any]) -> float:
        try:
            v = float(d.get("jitter_ms")) if d.get("jitter_ms") is not None else -1.0
        except (TypeError, ValueError):
            return -1.0
        return v

    def _stability(d: dict[str, Any]) -> float:
        try:
            v = (
                float(d.get("stability_pct"))
                if d.get("stability_pct") is not None
                else -1.0
            )
        except (TypeError, ValueError):
            return -1.0
        return v

    def _uptime(d: dict[str, Any]) -> float:
        try:
            v = (
                float(d.get("uptime_pct"))
                if d.get("uptime_pct") is not None
                else -1.0
            )
        except (TypeError, ValueError):
            return -1.0
        return v

    return arrange_by_category_slots(
        items,
        avg_of=lambda d: d.get("avg_ping", -1),
        label_of=lambda d: d.get("label") or "",
        device_of=lambda d: d.get("device_count") or 1,
        download_of=lambda d: d.get("download_kbps") or 0,
        upload_of=lambda d: d.get("upload_kbps") or 0,
        packet_of=_packet,
        jitter_of=_jitter,
        stability_of=_stability,
        uptime_of=_uptime,
        category_of=lambda d: d.get("order_kind")
        or d.get("category_name")
        or d.get("category")
        or "",
        cost_of=lambda d: d.get("usage_cost"),
    )


def arrange_subscription_rows(
    rows: list[dict[str, Any]],
    *,
    ping_rank_of: Callable[[dict[str, Any]], Any] | None = None,
    leftover_random: bool = True,
    leftover_avoid: set[str] | frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """Order one user's sub feed by group.order_kind slots.

    Layout is fixed whether or not AstraPing has scores:
      60 direct → 18 tunnel → 2 gaming → 20 leftover
      (leftover = random sample from best configs not already in the head)

    ``ping_rank_of`` only ranks *inside* a slot (lower positive = better).
    Missing / non-positive rank → still stays in its order_kind slot.
    """

    def _kind(row: dict[str, Any]) -> str:
        return normalize_order_kind(
            str(row.get("order_kind") or row.get("category_name") or "")
        )

    def _avg(row: dict[str, Any]) -> float:
        if ping_rank_of is None:
            return -1.0
        try:
            v = float(ping_rank_of(row))
        except (TypeError, ValueError):
            return -1.0
        if v <= 0 or v >= 10**6:
            return -1.0
        return v

    def _row_id(row: dict[str, Any]) -> str:
        link = str(row.get("link") or "").strip()
        return link.split("#", 1)[0].lower() if link else ""

    for row in rows:
        row["order_kind"] = _kind(row)

    return arrange_by_category_slots(
        rows,
        avg_of=_avg,
        label_of=lambda row: str(row.get("config_tag") or ""),
        category_of=_kind,
        cost_of=lambda row: row.get("usage_cost"),
        leftover_random=bool(leftover_random),
        leftover_pool_factor=8,
        leftover_avoid=leftover_avoid,
        leftover_id_of=_row_id,
    )
