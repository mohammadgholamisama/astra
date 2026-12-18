from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_admin
from app.core.database import get_db
from app.schemas.config_order import (
    ConfigOrderManualLockBody,
    ConfigOrderSaveBody,
    ConfigOrderWorkspaceOut,
    PingRankBody,
)
from app.services import config_orders as order_svc
from app.services import site_settings as site_svc

router = APIRouter(tags=["Config Order"])


@router.get("/api/admin/config-order", response_model=ConfigOrderWorkspaceOut)
async def get_config_order(
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    return await order_svc.list_workspace(db)


@router.put("/api/admin/config-order", response_model=ConfigOrderWorkspaceOut)
async def put_config_order(
    body: ConfigOrderSaveBody,
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    try:
        return await order_svc.save_order(db, body.items)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.put("/api/admin/config-order/manual-lock", response_model=ConfigOrderWorkspaceOut)
async def put_config_order_manual_lock(
    body: ConfigOrderManualLockBody,
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    """Toggle: ON = keep admin drag order (ignore app tests on sub).

    OFF = arrange by multi-device averages from the app; last 20 rotate
    on each subscription Update.
    """
    await site_svc.set_config_order_manual(db, bool(body.enabled))
    return await order_svc.list_workspace(db)


@router.put("/api/admin/config-order/app-tests")
async def set_config_order_app_tests(
    body: ConfigOrderManualLockBody,
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    await site_svc.set_config_order_app_tests(db, body.enabled)
    return {"enabled": body.enabled}


@router.post("/api/admin/config-order/ping-rank", response_model=ConfigOrderWorkspaceOut)
async def apply_ping_rank(
    body: PingRankBody,
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    """Reorder config-order from multi-device ping averages (host/port/match_host).

    Called by the Go ping-hub every ~10 minutes (X-Api-Key auth).
    When manual-lock is on, scores are stored but order is not rewritten.
    """
    if not body.items:
        raise HTTPException(status_code=400, detail="items required")
    try:
        payload = [it.model_dump() for it in body.items]
        return await order_svc.apply_ping_rank(db, payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/api/admin/config-order/sample")
async def refresh_config_order_samples(
    force: bool = Query(False, description="Wipe remotes and rebuild from scratch"),
    db: AsyncSession = Depends(get_db),
    _admin=Depends(get_current_admin),
):
    """Refresh order-sample on every sales panel via workers (soft by default).

    Soft path keeps healthy remotes and only heals gaps. Pass ``force=true`` to
    wipe remotes and rebuild from scratch (slow).
    """
    try:
        stats = await order_svc.create_or_refresh_samples(db, force_wipe=bool(force))
        workspace = await order_svc.list_workspace(db)
        return {
            "ok": True,
            "sample": stats,
            "workspace": workspace.model_dump(),
        }
    except ValueError as exc:
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001
            pass
        raise HTTPException(
            status_code=500,
            detail=f"خطا هنگام ساخت نمونه روی همه پنل‌ها: {exc}",
        ) from exc


@router.get("/api/admin/config-order/quality")
def quality_stats(page: int = Query(1, ge=1), _admin=Depends(get_current_admin)):
    import json
    import time

    from app.core.redis_cache import get_redis
    from app.services.iran_operators import operator_label

    redis = get_redis()
    if redis is None:
        raise HTTPException(503, "Redis unavailable")
    now = int(time.time())
    start = now - 3600
    key = "astra:sub-quality:v1:recent"
    devices = {}
    runs = {}
    samples = responsive = 0
    aliases = {}

    # Normalize historical device IDs before counting or paginating devices.
    for offset in range(0, redis.zcount(key, start, now), 500):
        reports = [
            (json.loads(payload), received)
            for payload, received in redis.zrevrangebyscore(key, now, start, offset, 500, withscores=True)
        ]
        pending = sorted({event[1] for event, _ in reports} - aliases.keys())
        if pending:
            values = redis.mget([f"astra:sub-quality:v1:device-alias:{device}" for device in pending])
            aliases.update((device, value.decode() if value else device) for device, value in zip(pending, values))
        for event, received in reports:
            _, device, network, count, passed, _ping, _jitter, _loss, *meta = event
            device = aliases[device]
            row = devices.setdefault(device, {
                "id": device.upper(), "last_seen": int(received), "samples": 0,
                "responsive": 0, "networks": {}, "network_details": {}, "latest_run": None, "run_count": 0,
            })
            label = operator_label(network)
            row["networks"][label] = row["networks"].get(label, 0) + count
            source = meta[4] if len(meta) >= 5 and meta[4] in ("asn", "unknown") else "legacy"
            if source == "asn" and len(meta) >= 7:
                number, organization = meta[5:7]
                if number == 49666:
                    label = "شرکت ارتباطات زیرساخت (AS49666)"
                elif network == "other" and isinstance(number, int) and number > 0:
                    name = organization.strip()[:160] if isinstance(organization, str) else ""
                    label = f"{name} (AS{number})" if name else f"AS{number}"
            details = row["network_details"].setdefault((label, source), {
                "name": label, "source": source, "samples": 0, "responsive": 0,
                "last_seen": int(received),
            })
            details["last_seen"] = max(details["last_seen"], int(received))
            details["samples"] += count
            details["responsive"] += passed
            row["samples"] += count
            row["responsive"] += passed
            samples += count
            responsive += passed
            if len(meta) < 4 or not meta[0]:
                continue
            run_id, selected, eligible, measured = meta[:4]
            run_key = (device, run_id)
            if run_key not in runs:
                runs[run_key] = {
                    "selected": selected, "eligible": eligible, "measured": measured,
                    "received": int(received), "samples": 0, "responsive": 0,
                }
            run = runs[run_key]
            run["samples"] += count
            run["responsive"] += passed
            if row["latest_run"] is None:
                row["latest_run"] = run
            row.setdefault("_runs", set()).add(run_id)

    page_size = 20
    first = (page - 1) * page_size
    rows = list(devices.values())[first:first + page_size]
    for row in rows:
        row["run_count"] = len(row.pop("_runs", ()))
        row["network_details"] = sorted(row["network_details"].values(), key=lambda item: (-item["samples"], item["name"], item["source"]))
    return {
        "start": start, "end": now, "samples": samples, "responsive": responsive,
        "device_count": len(devices), "run_count": len(runs), "devices": rows,
        "pages": max(1, (len(devices) + page_size - 1) // page_size),
    }
