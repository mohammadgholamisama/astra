"""Category + quality-aware sub order.

Layout (every config participates — ping only ranks inside a slot):
  1) up to 60 مستقیم — sorted by usage_cost↑ then quality
  2) up to 18 تانل — sorted by usage_cost↑ then quality
  3) up to 2 گیمینگ — sorted by usage_cost↑ then quality
  4) up to 20 leftover — from remaining configs NOT already in the sub
     (best pool, randomly sampled each build so Update rotates)

Panel floor (independent of ping): every panel that has configs in the
inventory must keep at least ``MIN_PER_PANEL`` configs inside the stable
head (slots 1…80). The rotating leftover-20 never carries this guarantee.

Missing buckets shrink cleanly: 5 direct + only tunnels → 5 + 18 + 0 + 20.
Category comes ONLY from group.order_kind — never from remark text.
"""

from __future__ import annotations

import random
from collections import Counter
from typing import Any, Callable, TypeVar

T = TypeVar("T")

DIRECT_SLOT = 60
TUNNEL_SLOT = 18
GAMING_SLOT = 2
LEFTOVER_SLOT = 20
# Hard cap for normal user subscription feed (probe/app gets uncapped)
SUB_MAX_CONFIGS = DIRECT_SLOT + TUNNEL_SLOT + GAMING_SLOT + LEFTOVER_SLOT  # 100
HEAD_SLOTS = DIRECT_SLOT + TUNNEL_SLOT + GAMING_SLOT  # 80
MIN_PER_PANEL = 2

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


def normalize_panel_keys(raw: Any) -> tuple[str, ...]:
    """Stable panel keys from panel_id / panel_ids / panel_names / panel_name."""
    if raw is None:
        return ()
    if isinstance(raw, (list, tuple, set, frozenset)):
        out: list[str] = []
        seen: set[str] = set()
        for part in raw:
            for k in normalize_panel_keys(part):
                if k not in seen:
                    seen.add(k)
                    out.append(k)
        return tuple(out)
    if isinstance(raw, dict):
        for key in ("panel_id", "id", "panel_name", "name"):
            if key in raw and raw[key] is not None:
                return normalize_panel_keys(raw[key])
        return ()
    text = str(raw).strip()
    if not text or text.lower() in ("none", "null", "0", "unknown"):
        return ()
    return (text,)


def _default_panel_keys(it: Any) -> tuple[str, ...]:
    """Best-effort panel keys when caller did not pass ``panel_of``."""
    if isinstance(it, dict):
        keys = normalize_panel_keys(it.get("panel_ids") or it.get("panel_id"))
        if keys:
            return keys
        keys = normalize_panel_keys(it.get("panel_names") or it.get("panel_name"))
        if keys:
            return keys
        return ()
    for attr in ("panel_ids", "panel_id", "panel_names", "panel_name"):
        if hasattr(it, attr):
            keys = normalize_panel_keys(getattr(it, attr, None))
            if keys:
                return keys
    return ()


def _ensure_panel_floor_in_head(
    head: list[T],
    pool: list[T],
    *,
    panel_keys_of: Callable[[T], tuple[str, ...]],
    worse_than: Callable[[T, T], bool],
    head_cap: int,
    min_per: int,
) -> tuple[list[T], list[T]]:
    """Inject under-represented panels into the stable head (not the rotating tail).

    Displaces excess configs from panels already above the floor so category
    ranking stays the default, while every panel with inventory gets ≥ min_per
    seats inside ``head_cap`` when capacity allows.
    """
    if min_per <= 0 or head_cap <= 0:
        return head, pool

    def _keys(it: T) -> tuple[str, ...]:
        try:
            return tuple(panel_keys_of(it) or ())
        except Exception:  # noqa: BLE001
            return ()

    inventory: dict[str, list[T]] = {}
    for it in list(head) + list(pool):
        for k in _keys(it):
            inventory.setdefault(k, []).append(it)
    if not inventory:
        return head, pool

    # Soft cap: cannot guarantee min_per for more panels than head can hold
    max_panels = max(1, head_cap // max(1, min_per))
    # Prefer panels that already have more inventory (real coverage)
    panel_order = sorted(
        inventory.keys(),
        key=lambda p: (-len({id(x) for x in inventory[p]}), p),
    )[:max_panels]

    head_ids = {id(x) for x in head}
    pool_list = [x for x in pool if id(x) not in head_ids]

    def _recount() -> Counter[str]:
        c: Counter[str] = Counter()
        for it in head:
            for k in _keys(it):
                c[k] += 1
        return c

    counts = _recount()

    def _can_displace(it: T) -> bool:
        keys = _keys(it)
        if not keys:
            return True  # unknown panel — fair game
        return all(counts.get(k, 0) > min_per for k in keys)

    for panel in panel_order:
        have = int(counts.get(panel, 0))
        need = min_per - have
        if need <= 0:
            continue
        # Candidates from this panel not already in head, best first (pool order
        # is already quality-sorted when caller sorted leftover).
        cand_src = [
            x
            for x in inventory.get(panel, [])
            if id(x) not in head_ids and panel in _keys(x)
        ]
        # Prefer items already in pool_list order; fall back to inventory order
        pool_rank = {id(x): i for i, x in enumerate(pool_list)}
        cand_src.sort(key=lambda x: pool_rank.get(id(x), 10**9))

        for cand in cand_src:
            if need <= 0:
                break
            if id(cand) in head_ids:
                continue

            if len(head) < head_cap:
                head.append(cand)
                head_ids.add(id(cand))
                pool_list = [x for x in pool_list if id(x) != id(cand)]
                for k in _keys(cand):
                    counts[k] += 1
                need -= 1
                continue

            # Head full — displace worst excess item
            victims = [x for x in head if _can_displace(x) and id(x) != id(cand)]
            if not victims:
                # Last resort: displace worst item that still leaves every panel ≥1
                victims = [
                    x
                    for x in head
                    if id(x) != id(cand)
                    and all(counts.get(k, 0) > 1 for k in _keys(x) or ("__none__",))
                ]
            if not victims:
                break
            victim = victims[0]
            for v in victims[1:]:
                if worse_than(v, victim):
                    victim = v

            # Swap
            head = [x for x in head if id(x) != id(victim)]
            for k in _keys(victim):
                counts[k] = max(0, counts.get(k, 0) - 1)
            head_ids.discard(id(victim))
            pool_list.append(victim)

            head.append(cand)
            head_ids.add(id(cand))
            pool_list = [x for x in pool_list if id(x) != id(cand)]
            for k in _keys(cand):
                counts[k] += 1
            need -= 1

    # Keep relative order stable: original head order for survivors, then
    # newly injected items already appended at the end of their category phase.
    return head, pool_list


def arrange_by_category_slots(
    items: list[T],
    *,
    avg_of: Callable[[T], Any],
    subscription_key: Callable[[T], tuple] | None = None,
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
    panel_of: Callable[[T], Any] | None = None,
    min_per_panel: int = MIN_PER_PANEL,
    direct_slot: int = DIRECT_SLOT,
    tunnel_slot: int = TUNNEL_SLOT,
    gaming_slot: int = GAMING_SLOT,
    leftover_slot: int = LEFTOVER_SLOT,
    leftover_random: bool = False,
    leftover_pool_factor: int = 8,
    leftover_avoid: set[str] | frozenset[str] | None = None,
    leftover_id_of: Callable[[T], str] | None = None,
    fill_head: bool = False,
    # Deprecated kwargs kept so old call sites don't break
    tunnel_per_cost: int | None = None,
    tunnel_budget: int | None = None,
) -> list[T]:
    """Sort items into category slots then leftover by quality.

    ``category_of`` must return group.order_kind (or alias). Labels are ignored.
    Empty buckets simply contribute zero rows — never steal from another kind.

    After category fill, ``panel_of`` (or built-in panel_id/panel_names) enforces
    at least ``min_per_panel`` configs per panel inside the stable head
    (direct+tunnel+gaming). The rotating leftover never satisfies this floor.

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
        if subscription_key is not None:
            return (*subscription_key(it), _cost(it))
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

    # 3b) Panel floor inside the stable head (never the rotating leftover).
    head_cap = max(0, int(direct_slot) + int(tunnel_slot) + int(gaming_slot))
    leftover = [it for it in items if id(it) not in picked]
    leftover.sort(key=segment_key)

    def _panel_keys(it: T) -> tuple[str, ...]:
        if panel_of is not None:
            try:
                return normalize_panel_keys(panel_of(it))
            except Exception:  # noqa: BLE001
                return ()
        return _default_panel_keys(it)

    def _worse(a: T, b: T) -> bool:
        # True when a is worse (should be displaced before b)
        return segment_key(a) > segment_key(b)

    if int(min_per_panel or 0) > 0 and head_cap > 0:
        head, leftover = _ensure_panel_floor_in_head(
            head,
            leftover,
            panel_keys_of=_panel_keys,
            worse_than=_worse,
            head_cap=head_cap,
            min_per=int(min_per_panel),
        )
        # Re-sort leftover after swaps; keep head order (category + injections)
        leftover.sort(key=segment_key)

    if fill_head and len(head) < head_cap:
        vacancies = head_cap - len(head)
        head.extend(leftover[:vacancies])
        leftover = leftover[vacancies:]

    # 4) leftover — from configs NOT already in the sub head (60+18+2).
    lim = max(0, int(leftover_slot))
    if lim <= 0 or not leftover:
        return head
    if not leftover_random:
        return head + leftover[:lim]
    if len(leftover) <= lim:
        if subscription_key is not None:
            random.shuffle(leftover)
        return head + leftover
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
    if subscription_key is None:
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
    quality_key: Callable[[dict], tuple] | None = None,
    leftover_random: bool = True,
    leftover_avoid: set[str] | frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """Order one user's sub feed by group.order_kind slots.

    Layout is fixed whether or not AstraPing has scores:
      60 direct → 18 tunnel → 2 gaming → 20 leftover
      (leftover = random sample from best configs not already in the head)
      Panel diversity cannot displace a better route or change the quotas.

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

    def _panel(row: dict[str, Any]) -> Any:
        return (
            row.get("panel_ids")
            or row.get("panel_id")
            or row.get("panel_names")
            or row.get("panel_name")
        )

    for row in rows:
        row["order_kind"] = _kind(row)

    return arrange_by_category_slots(
        rows,
        avg_of=_avg,
        min_per_panel=0,
        subscription_key=quality_key or (lambda row: (v if (v := _avg(row)) > 0 else float("inf"),)),
        label_of=lambda row: str(row.get("config_tag") or ""),
        category_of=_kind,
        cost_of=lambda row: row.get("usage_cost"),
        panel_of=_panel,
        leftover_random=bool(leftover_random),
        leftover_pool_factor=8,
        leftover_avoid=leftover_avoid,
        leftover_id_of=_row_id,
        fill_head=True,
    )
