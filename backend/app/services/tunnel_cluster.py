"""Iran tunnel cluster — free Cloudflare DNS failover (single A record).

Health: TCP on all ports, then HTTPS GET /health via origin IP + real SNI
(proves the Astra app behind the edge can serve the sub path — not just open port).
Interval: 30s background worker.
Failback: 3 consecutive successes on a higher-priority edge.
"""

from __future__ import annotations

import asyncio
import json
import logging
import socket
import ssl
import time
from datetime import datetime, timezone
from typing import Any

import httpx
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import AsyncSessionLocal
from app.models.tunnel_cluster import (
    TunnelClusterEdge,
    TunnelClusterLog,
    TunnelClusterSettings,
)

logger = logging.getLogger("astra.tunnel_cluster")

CHECK_INTERVAL_SEC = 30
TCP_TIMEOUT_SEC = 3.0
HTTPS_TIMEOUT_SEC = 5.0
HEALTH_PATH = "/health"
CF_ORIGIN_ERRORS = {521, 522, 523, 524, 525, 526}
FAILBACK_STREAK = 3
LOG_KEEP = 500

DEFAULT_EDGES: list[dict[str, Any]] = [
    {
        "name": "پیشگامان",
        "ip": "5.202.8.221",
        "priority": 1,
        "health_ports": [443],
        "note": "دیتاسنتر پیشگامان",
    },
    {
        "name": "سپهر سبز",
        "ip": "194.48.198.250",
        "priority": 2,
        "health_ports": [443],
        "note": "دیتاسنتر سپهر",
    },
    {
        "name": "رسپینا",
        "ip": "45.144.17.110",
        "priority": 3,
        "health_ports": [443],
        "note": "دیتاسنتر رسپینا",
    },
    {
        "name": "فن‌آوا",
        "ip": "91.217.166.47",
        "priority": 4,
        "health_ports": [443],
        "note": "دیتاسنتر فن‌آوا",
    },
]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _mask_token(tok: str) -> str:
    t = (tok or "").strip()
    if len(t) < 10:
        return "***" if t else ""
    return f"{t[:6]}…{t[-4:]}"


def _cf_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token.strip()}",
        "Content-Type": "application/json",
    }


def _cf_err(payload: dict[str, Any]) -> str:
    errs = payload.get("errors") or []
    if not errs:
        return ""
    e0 = errs[0] if isinstance(errs[0], dict) else {"message": str(errs[0])}
    code = e0.get("code")
    msg = str(e0.get("message") or e0)
    return f"{code}: {msg}" if code is not None else msg[:300]


def tcp_probe(ip: str, ports: list[int], timeout: float = TCP_TIMEOUT_SEC) -> dict[str, Any]:
    """All ports must accept TCP; returns ok + max latency + per-port detail."""
    ports_n = [int(p) for p in (ports or []) if int(p) > 0]
    if not ports_n:
        ports_n = [443]
    details: list[dict[str, Any]] = []
    max_ms = 0.0
    all_ok = True
    for port in ports_n:
        t0 = time.time()
        try:
            with socket.create_connection((ip, port), timeout=timeout):
                ms = (time.time() - t0) * 1000.0
                max_ms = max(max_ms, ms)
                details.append({"port": port, "ok": True, "latency_ms": round(ms, 1)})
        except OSError as exc:
            all_ok = False
            ms = (time.time() - t0) * 1000.0
            max_ms = max(max_ms, ms)
            details.append(
                {
                    "port": port,
                    "ok": False,
                    "latency_ms": round(ms, 1),
                    "error": str(exc)[:120],
                }
            )
    return {
        "ok": all_ok,
        "latency_ms": round(max_ms, 1) if details else None,
        "ports": details,
        "error": "" if all_ok else "port(s) closed/unreachable",
    }


def _tunnel_host(settings: TunnelClusterSettings) -> str:
    host = (settings.subdomain or "").strip().lower().rstrip(".")
    if host:
        return host
    root = (settings.root_domain or "vokqem.ir").strip().lower().lstrip(".")
    return f"sub.{root}" if root else "sub.vokqem.ir"


async def cloudflare_origin_error(host: str) -> int | None:
    """Detect a Cloudflare-to-origin failure that direct health checks miss."""
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(25.0, connect=5.0)) as client:
            response = await client.get(
                f"https://{host}{HEALTH_PATH}",
                params={"_astra_probe": time.time_ns()},
                headers={"Cache-Control": "no-cache"},
            )
    except httpx.HTTPError:
        return None
    if "cf-ray" in response.headers and response.status_code in CF_ORIGIN_ERRORS:
        return response.status_code
    return None


def https_health_probe(
    ip: str,
    host: str,
    *,
    path: str = HEALTH_PATH,
    timeout: float = HTTPS_TIMEOUT_SEC,
) -> dict[str, Any]:
    """HTTPS GET /health via origin IP with real SNI/Host (like curl --resolve).

    Marks healthy only when TLS negotiates and the Astra app returns HTTP 200
    with ``{"status":"ok"}`` — open TCP alone is not enough.
    """
    host = (host or "").strip().lower().rstrip(".")
    if not host:
        return {"ok": False, "latency_ms": None, "error": "missing health host"}
    path = path if path.startswith("/") else f"/{path}"
    t0 = time.time()
    raw: socket.socket | None = None
    ssock: ssl.SSLSocket | None = None
    try:
        raw = socket.create_connection((ip, 443), timeout=timeout)
        raw.settimeout(timeout)
        # Origin cert may be CF/edge-managed; focus on app liveness via SNI route.
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        ssock = ctx.wrap_socket(raw, server_hostname=host)
        raw = None  # owned by ssock
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}\r\n"
            f"User-Agent: Astra-Tunnel-Cluster/1\r\n"
            f"Accept: application/json,*/*\r\n"
            f"Connection: close\r\n"
            f"\r\n"
        ).encode("ascii")
        ssock.sendall(req)
        buf = bytearray()
        while len(buf) < 65536:
            chunk = ssock.recv(4096)
            if not chunk:
                break
            buf.extend(chunk)
            if b"\r\n\r\n" in buf and (
                b"Content-Length:" in buf[: buf.find(b"\r\n\r\n")].lower()
                or buf.lower().startswith(b"http/1.1 200")
                or len(buf) > 2048
            ):
                # Enough for /health JSON; stop early when headers+body landed.
                if b"\r\n\r\n" in buf:
                    head, _, body = bytes(buf).partition(b"\r\n\r\n")
                    cl = 0
                    for line in head.split(b"\r\n")[1:]:
                        if line.lower().startswith(b"content-length:"):
                            try:
                                cl = int(line.split(b":", 1)[1].strip() or 0)
                            except ValueError:
                                cl = 0
                            break
                    if cl and len(body) >= cl:
                        break
                    if not cl and body.strip():
                        break
        ms = round((time.time() - t0) * 1000.0, 1)
        text = bytes(buf).decode("utf-8", errors="replace")
        if "\r\n\r\n" not in text:
            return {
                "ok": False,
                "latency_ms": ms,
                "http_code": 0,
                "error": "empty HTTPS response",
            }
        head, _, body = text.partition("\r\n\r\n")
        status_line = head.split("\r\n", 1)[0]
        try:
            http_code = int(status_line.split()[1])
        except (IndexError, ValueError):
            http_code = 0
        body_s = (body or "").strip()
        status_ok = False
        try:
            payload = json.loads(body_s) if body_s else {}
            status_ok = isinstance(payload, dict) and str(
                payload.get("status") or ""
            ).lower() in ("ok", "healthy", "up")
        except json.JSONDecodeError:
            status_ok = '"status":"ok"' in body_s.lower().replace(" ", "")
        ok = http_code == 200 and status_ok
        err = ""
        if not ok:
            if http_code != 200:
                err = f"HTTPS /health → HTTP {http_code or '?'}"
            else:
                err = "HTTPS /health بدون status=ok"
        return {
            "ok": ok,
            "latency_ms": ms,
            "http_code": http_code,
            "body_preview": body_s[:80],
            "error": err,
        }
    except OSError as exc:
        ms = round((time.time() - t0) * 1000.0, 1)
        return {
            "ok": False,
            "latency_ms": ms,
            "http_code": 0,
            "error": f"HTTPS: {str(exc)[:140]}",
        }
    finally:
        try:
            if ssock is not None:
                ssock.close()
            elif raw is not None:
                raw.close()
        except OSError:
            pass


def edge_health_probe(
    ip: str,
    ports: list[int],
    host: str,
) -> dict[str, Any]:
    """Full edge check: TCP ports first, then real HTTPS /health for the sub host."""
    tcp = tcp_probe(ip, ports)
    if not tcp.get("ok"):
        return {
            "ok": False,
            "latency_ms": tcp.get("latency_ms"),
            "ports": tcp.get("ports"),
            "http_code": 0,
            "error": tcp.get("error") or "TCP failed",
            "stage": "tcp",
        }
    https = https_health_probe(ip, host)
    # Prefer HTTPS latency (end-to-end app path); keep TCP detail for logs/UI.
    return {
        "ok": bool(https.get("ok")),
        "latency_ms": https.get("latency_ms") or tcp.get("latency_ms"),
        "ports": tcp.get("ports"),
        "http_code": https.get("http_code") or 0,
        "body_preview": https.get("body_preview") or "",
        "error": "" if https.get("ok") else (https.get("error") or "HTTPS /health failed"),
        "stage": "https" if https.get("ok") else "https",
    }


async def _get_settings(db: AsyncSession) -> TunnelClusterSettings:
    row = await db.get(TunnelClusterSettings, 1)
    if row is None:
        row = TunnelClusterSettings(
            id=1,
            root_domain="vokqem.ir",
            subdomain="sub.vokqem.ir",
            proxied=True,
            auto_failover=True,
        )
        db.add(row)
        await db.flush()
    return row


async def ensure_seeded(db: AsyncSession) -> None:
    """Create settings + default Iran edges; add any missing default IPs."""
    settings = await _get_settings(db)
    existing = (
        await db.execute(select(TunnelClusterEdge))
    ).scalars().all()
    by_ip = {(e.ip or "").strip(): e for e in existing}
    if not existing:
        for e in DEFAULT_EDGES:
            db.add(
                TunnelClusterEdge(
                    name=e["name"],
                    ip=e["ip"],
                    priority=int(e["priority"]),
                    health_ports=list(e["health_ports"]),
                    enabled=True,
                    note=e.get("note") or "",
                )
            )
        await db.flush()
    else:
        changed = False
        for e in DEFAULT_EDGES:
            ip = str(e["ip"]).strip()
            row = by_ip.get(ip)
            if row is None:
                db.add(
                    TunnelClusterEdge(
                        name=e["name"],
                        ip=ip,
                        priority=int(e["priority"]),
                        health_ports=list(e["health_ports"]),
                        enabled=True,
                        note=e.get("note") or "",
                    )
                )
                changed = True
                continue
            # Keep display name/note/priority in sync with defaults for known edges
            if row.name != e["name"]:
                row.name = e["name"]
                changed = True
            note = e.get("note") or ""
            if (row.note or "") != note:
                row.note = note
                changed = True
            if int(row.priority or 0) != int(e["priority"]):
                row.priority = int(e["priority"])
                changed = True
        if changed:
            await db.flush()

    # One-time import of previously saved CF token from file (if DB token empty)
    if not (settings.api_token or "").strip():
        try:
            from pathlib import Path
            import json

            p = Path("/opt/astra/data/sub_cluster_cf.json")
            if p.is_file():
                raw = json.loads(p.read_text(encoding="utf-8"))
                tok = (raw.get("api_token") or "").strip()
                if tok:
                    settings.api_token = tok
                zid = (raw.get("zone_id") or "").strip()
                if zid and not settings.zone_id:
                    settings.zone_id = zid
        except Exception:  # noqa: BLE001
            logger.debug("legacy cf token import skipped", exc_info=True)


async def _add_log(
    db: AsyncSession,
    *,
    level: str,
    event: str,
    message: str,
    from_ip: str = "",
    to_ip: str = "",
    edge_id: int | None = None,
    meta: dict | None = None,
) -> None:
    db.add(
        TunnelClusterLog(
            level=level,
            event=event,
            message=message[:2000],
            from_ip=from_ip or "",
            to_ip=to_ip or "",
            edge_id=edge_id,
            meta=meta,
        )
    )
    # Trim old logs
    ids = (
        await db.execute(
            select(TunnelClusterLog.id)
            .order_by(TunnelClusterLog.id.desc())
            .offset(LOG_KEEP)
        )
    ).scalars().all()
    if ids:
        await db.execute(
            delete(TunnelClusterLog).where(TunnelClusterLog.id.in_(list(ids)))
        )


def _edge_out(e: TunnelClusterEdge, *, active_id: int | None) -> dict[str, Any]:
    ports = e.health_ports if isinstance(e.health_ports, list) else [443]
    return {
        "id": e.id,
        "name": e.name,
        "ip": e.ip,
        "priority": e.priority,
        "health_ports": ports,
        "enabled": bool(e.enabled),
        "healthy": e.healthy,
        "last_latency_ms": e.last_latency_ms,
        "consecutive_ok": e.consecutive_ok,
        "consecutive_fail": e.consecutive_fail,
        "last_error": e.last_error or "",
        "last_check_at": e.last_check_at.isoformat() if e.last_check_at else None,
        "note": e.note or "",
        "is_active": active_id is not None and e.id == active_id,
    }


async def snapshot(db: AsyncSession) -> dict[str, Any]:
    await ensure_seeded(db)
    settings = await _get_settings(db)
    edges = (
        await db.execute(
            select(TunnelClusterEdge).order_by(
                TunnelClusterEdge.priority.asc(), TunnelClusterEdge.id.asc()
            )
        )
    ).scalars().all()
    logs = (
        await db.execute(
            select(TunnelClusterLog)
            .order_by(TunnelClusterLog.id.desc())
            .limit(40)
        )
    ).scalars().all()
    active_id = settings.active_edge_id
    return {
        "ok": True,
        "settings": {
            "token_set": bool((settings.api_token or "").strip()),
            "token_masked": _mask_token(settings.api_token or ""),
            "root_domain": settings.root_domain,
            "subdomain": settings.subdomain,
            "zone_id": settings.zone_id or "",
            "record_id": settings.record_id or "",
            "proxied": bool(settings.proxied),
            "auto_failover": bool(settings.auto_failover),
            "active_edge_id": active_id,
            "active_ip": settings.active_ip or "",
            "last_error": settings.last_error or "",
            "last_ok": settings.last_ok,
            "last_check_at": settings.last_check_at.isoformat()
            if settings.last_check_at
            else None,
            "last_sync_at": settings.last_sync_at.isoformat()
            if settings.last_sync_at
            else None,
            "check_interval_sec": CHECK_INTERVAL_SEC,
        },
        "edges": [_edge_out(e, active_id=active_id) for e in edges],
        "logs": [
            {
                "id": lg.id,
                "level": lg.level,
                "event": lg.event,
                "message": lg.message,
                "from_ip": lg.from_ip,
                "to_ip": lg.to_ip,
                "edge_id": lg.edge_id,
                "created_at": lg.created_at.isoformat() if lg.created_at else None,
            }
            for lg in logs
        ],
    }


async def save_settings(
    db: AsyncSession,
    *,
    api_token: str | None = None,
    root_domain: str | None = None,
    subdomain: str | None = None,
    proxied: bool | None = None,
    auto_failover: bool | None = None,
    clear_token: bool = False,
) -> dict[str, Any]:
    await ensure_seeded(db)
    settings = await _get_settings(db)
    if clear_token:
        settings.api_token = ""
    elif api_token is not None and api_token.strip():
        settings.api_token = api_token.strip()
    if root_domain is not None and root_domain.strip():
        settings.root_domain = root_domain.strip().lower().lstrip(".")
    if subdomain is not None and subdomain.strip():
        settings.subdomain = subdomain.strip().lower().rstrip(".")
    if proxied is not None:
        settings.proxied = bool(proxied)
    if auto_failover is not None:
        settings.auto_failover = bool(auto_failover)
    await db.commit()
    return await snapshot(db)


async def upsert_edge(
    db: AsyncSession,
    *,
    edge_id: int | None,
    name: str,
    ip: str,
    priority: int,
    health_ports: list[int],
    enabled: bool = True,
    note: str = "",
) -> dict[str, Any]:
    await ensure_seeded(db)
    ports = [int(p) for p in (health_ports or []) if int(p) > 0] or [443]
    if edge_id:
        edge = await db.get(TunnelClusterEdge, edge_id)
        if not edge:
            return {"ok": False, "message": "لبه پیدا نشد"}
    else:
        edge = TunnelClusterEdge()
        db.add(edge)
    edge.name = (name or ip).strip()[:120]
    edge.ip = ip.strip()
    edge.priority = int(priority)
    edge.health_ports = ports
    edge.enabled = bool(enabled)
    edge.note = (note or "")[:200]
    await db.commit()
    return {"ok": True, "message": "لبه ذخیره شد", **(await snapshot(db))}


async def delete_edge(db: AsyncSession, edge_id: int) -> dict[str, Any]:
    edge = await db.get(TunnelClusterEdge, edge_id)
    if not edge:
        return {"ok": False, "message": "لبه پیدا نشد"}
    settings = await _get_settings(db)
    if settings.active_edge_id == edge_id:
        settings.active_edge_id = None
    await db.delete(edge)
    await db.commit()
    return {"ok": True, "message": "لبه حذف شد", **(await snapshot(db))}


def _resolve_zone_and_record(settings: TunnelClusterSettings) -> dict[str, Any]:
    """Sync: verify token, resolve zone_id, ensure A record exists, store record_id."""
    tok = (settings.api_token or "").strip()
    if not tok:
        return {"ok": False, "message": "توکن Cloudflare تنظیم نشده"}

    root = (settings.root_domain or "").strip().lower()
    host = (settings.subdomain or "").strip().lower()
    if not root or not host:
        return {"ok": False, "message": "دامنه اصلی و ساب‌دامین لازم است"}

    try:
        with httpx.Client(timeout=30.0) as client:
            vr = client.get(
                "https://api.cloudflare.com/client/v4/user/tokens/verify",
                headers=_cf_headers(tok),
            )
            vj = vr.json()
            if not vj.get("success"):
                return {
                    "ok": False,
                    "message": f"توکن نامعتبر: {_cf_err(vj) or vr.text[:200]}",
                }

            zr = client.get(
                "https://api.cloudflare.com/client/v4/zones",
                headers=_cf_headers(tok),
                params={"name": root},
            )
            zj = zr.json()
            if not zj.get("success"):
                return {
                    "ok": False,
                    "message": f"خواندن Zone ناموفق: {_cf_err(zj) or zr.text[:200]}",
                }
            zones = zj.get("result") or []
            if not zones:
                return {
                    "ok": False,
                    "message": f"زون «{root}» با این توکن پیدا نشد (Zone DNS Edit لازم است)",
                }
            zone_id = str(zones[0]["id"])
            settings.zone_id = zone_id

            rr = client.get(
                f"https://api.cloudflare.com/client/v4/zones/{zone_id}/dns_records",
                headers=_cf_headers(tok),
                params={"type": "A", "name": host, "per_page": 100},
            )
            rj = rr.json()
            if not rj.get("success"):
                return {
                    "ok": False,
                    "message": f"خواندن DNS ناموفق: {_cf_err(rj) or rr.text[:200]}",
                }
            records = list(rj.get("result") or [])

            # Prefer existing record_id if still present
            chosen = None
            if settings.record_id:
                for rec in records:
                    if str(rec.get("id")) == settings.record_id:
                        chosen = rec
                        break
            if chosen is None and records:
                # Prefer currently active_ip match, else first
                for rec in records:
                    if settings.active_ip and str(rec.get("content")) == settings.active_ip:
                        chosen = rec
                        break
                if chosen is None:
                    chosen = records[0]

            if chosen is None:
                # Create with best-priority edge IP (caller may pass); fallback placeholder
                seed_ip = (settings.active_ip or "").strip() or "1.1.1.1"
                cr = client.post(
                    f"https://api.cloudflare.com/client/v4/zones/{zone_id}/dns_records",
                    headers=_cf_headers(tok),
                    json={
                        "type": "A",
                        "name": host,
                        "content": seed_ip,
                        "ttl": 1,
                        "proxied": bool(settings.proxied),
                        "comment": "astra-tunnel-cluster",
                    },
                )
                cj = cr.json()
                if not cj.get("success"):
                    return {
                        "ok": False,
                        "message": f"ساخت رکورد A ناموفق: {_cf_err(cj) or cr.text[:200]}",
                    }
                chosen = cj.get("result") or {}

            settings.record_id = str(chosen.get("id") or "")
            settings.active_ip = str(chosen.get("content") or settings.active_ip or "")
            # Honor CF's current proxied flag if present
            if "proxied" in chosen:
                settings.proxied = bool(chosen.get("proxied"))

            # Single-active design: delete extra A records for the same name
            deleted_extra = 0
            keep_id = settings.record_id
            for rec in records:
                rid = str(rec.get("id") or "")
                if keep_id and rid and rid != keep_id:
                    dr = client.delete(
                        f"https://api.cloudflare.com/client/v4/zones/{zone_id}/dns_records/{rid}",
                        headers=_cf_headers(tok),
                    )
                    if dr.json().get("success"):
                        deleted_extra += 1

            msg = "اتصال کلادفلر OK"
            if deleted_extra:
                msg += f" · {deleted_extra} رکورد A اضافه حذف شد (فقط Active می‌ماند)"
            return {
                "ok": True,
                "message": msg,
                "zone_id": settings.zone_id,
                "record_id": settings.record_id,
                "active_ip": settings.active_ip,
                "proxied": settings.proxied,
                "deleted_extra": deleted_extra,
            }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": f"خطای Cloudflare: {exc}"}


def _put_dns_ip(settings: TunnelClusterSettings, new_ip: str) -> dict[str, Any]:
    tok = (settings.api_token or "").strip()
    zone_id = (settings.zone_id or "").strip()
    record_id = (settings.record_id or "").strip()
    host = (settings.subdomain or "").strip()
    if not (tok and zone_id and record_id and host):
        return {"ok": False, "message": "zone/record آماده نیست — اول Sync بزن"}
    try:
        with httpx.Client(timeout=30.0) as client:
            pr = client.put(
                f"https://api.cloudflare.com/client/v4/zones/{zone_id}/dns_records/{record_id}",
                headers=_cf_headers(tok),
                json={
                    "type": "A",
                    "name": host,
                    "content": new_ip,
                    "ttl": 1,
                    "proxied": bool(settings.proxied),
                    "comment": "astra-tunnel-cluster",
                },
            )
            pj = pr.json()
            if not pj.get("success"):
                return {
                    "ok": False,
                    "message": f"آپدیت DNS ناموفق: {_cf_err(pj) or pr.text[:200]}",
                }
            settings.active_ip = new_ip
            settings.last_sync_at = _now()
            return {"ok": True, "message": f"DNS → {new_ip}"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": f"آپدیت DNS خطا: {exc}"}


async def sync_and_test(db: AsyncSession) -> dict[str, Any]:
    """Verify token, resolve zone/record, run health checks, apply failover once."""
    await ensure_seeded(db)
    settings = await _get_settings(db)

    # Prefer seeding new A record with highest-priority enabled edge IP
    edges = (
        await db.execute(
            select(TunnelClusterEdge)
            .where(TunnelClusterEdge.enabled.is_(True))
            .order_by(TunnelClusterEdge.priority.asc(), TunnelClusterEdge.id.asc())
        )
    ).scalars().all()
    if edges and not settings.active_ip:
        settings.active_ip = edges[0].ip

    resolved = _resolve_zone_and_record(settings)
    if not resolved.get("ok"):
        settings.last_ok = False
        settings.last_error = str(resolved.get("message") or "sync failed")
        await _add_log(
            db,
            level="error",
            event="sync",
            message=settings.last_error,
        )
        await db.commit()
        snap = await snapshot(db)
        snap["ok"] = False
        snap["message"] = settings.last_error
        return snap

    await _add_log(
        db,
        level="info",
        event="sync",
        message=str(resolved.get("message") or "sync ok"),
        meta={
            "zone_id": settings.zone_id,
            "record_id": settings.record_id,
            "active_ip": settings.active_ip,
        },
    )
    # Run health + failover
    result = await run_health_cycle(db, reason="manual_sync")
    snap = await snapshot(db)
    snap["ok"] = bool(result.get("ok"))
    snap["message"] = result.get("message") or resolved.get("message")
    snap["sync"] = resolved
    snap["cycle"] = result
    return snap


async def run_health_cycle(db: AsyncSession, *, reason: str = "auto") -> dict[str, Any]:
    await ensure_seeded(db)
    settings = await _get_settings(db)
    edges = (
        await db.execute(
            select(TunnelClusterEdge).order_by(
                TunnelClusterEdge.priority.asc(), TunnelClusterEdge.id.asc()
            )
        )
    ).scalars().all()

    host = _tunnel_host(settings)

    async def _probe_edge(edge: TunnelClusterEdge) -> tuple[TunnelClusterEdge, dict[str, Any]]:
        ports = edge.health_ports if isinstance(edge.health_ports, list) else [443]
        probe = await asyncio.to_thread(edge_health_probe, edge.ip, ports, host)
        return edge, probe

    enabled = [e for e in edges if e.enabled]
    for edge in edges:
        if not edge.enabled:
            edge.healthy = False
            edge.last_error = "disabled"
            edge.last_check_at = _now()

    probed = await asyncio.gather(*[_probe_edge(e) for e in enabled]) if enabled else []

    healthy_ranked: list[TunnelClusterEdge] = []
    for edge, probe in probed:
        edge.last_check_at = _now()
        edge.last_latency_ms = probe.get("latency_ms")
        if probe.get("ok"):
            edge.healthy = True
            edge.consecutive_ok = int(edge.consecutive_ok or 0) + 1
            edge.consecutive_fail = 0
            edge.last_error = ""
            healthy_ranked.append(edge)
        else:
            edge.healthy = False
            edge.consecutive_fail = int(edge.consecutive_fail or 0) + 1
            edge.consecutive_ok = 0
            edge.last_error = probe.get("error") or "unhealthy"

    # Keep priority order (gather preserves input order of enabled list)
    healthy_ranked.sort(key=lambda e: (e.priority, e.id))

    settings.last_check_at = _now()

    if not settings.auto_failover:
        settings.last_ok = True
        settings.last_error = ""
        await db.commit()
        return {
            "ok": True,
            "message": "چک شد (failover خودکار خاموش است)",
            "healthy": [e.ip for e in healthy_ranked],
        }

    if not (settings.api_token and settings.zone_id and settings.record_id):
        # Still update health in DB
        settings.last_ok = False
        settings.last_error = "برای سوئیچ DNS اول Sync & Test بزن"
        await db.commit()
        return {"ok": False, "message": settings.last_error, "skipped_dns": True}

    if not healthy_ranked:
        settings.last_ok = False
        settings.last_error = "هیچ لبهٔ سالمی نیست — DNS دست نخورده"
        await _add_log(
            db,
            level="warn",
            event="check",
            message=settings.last_error,
        )
        await db.commit()
        return {"ok": False, "message": settings.last_error}

    # Choose target: highest priority healthy.
    # Failback to higher priority only after FAILBACK_STREAK consecutive oks.
    current_ip = (settings.active_ip or "").strip()
    current_edge = next((e for e in enabled if e.ip == current_ip), None)
    if current_edge and current_edge.healthy and len(healthy_ranked) > 1:
        edge_error = await cloudflare_origin_error(host)
        if edge_error is not None:
            current_edge.healthy = False
            current_edge.consecutive_ok = 0
            current_edge.consecutive_fail = int(current_edge.consecutive_fail or 0) + 1
            current_edge.last_error = f"Cloudflare HTTP {edge_error}"
            healthy_ranked = [edge for edge in healthy_ranked if edge.id != current_edge.id]
            reason = f"{reason}_cf_{edge_error}"
    best = healthy_ranked[0]
    target = best
    if current_edge:
        # If a strictly better (lower priority number) edge is healthy with streak,
        # fail back; otherwise if current still healthy keep it (avoid flapping
        # among same-tier). If current unhealthy, take best immediately.
        if current_edge.healthy:
            if best.priority < current_edge.priority:
                if int(best.consecutive_ok or 0) >= FAILBACK_STREAK:
                    target = best
                else:
                    target = current_edge
            else:
                target = current_edge
        else:
            target = best

    changed = False
    msg = f"Active={target.name} ({target.ip})"
    if target.ip != current_ip:
        put = _put_dns_ip(settings, target.ip)
        if not put.get("ok"):
            settings.last_ok = False
            settings.last_error = str(put.get("message") or "dns put failed")
            await _add_log(
                db,
                level="error",
                event="failover",
                message=settings.last_error,
                from_ip=current_ip,
                to_ip=target.ip,
                edge_id=target.id,
            )
            await db.commit()
            return {"ok": False, "message": settings.last_error}

        event = "failback" if current_ip and best.priority < (
            next((e.priority for e in edges if e.ip == current_ip), 999)
        ) and target.id == best.id else "failover"
        await _add_log(
            db,
            level="info",
            event=event,
            message=f"DNS {current_ip or '—'} → {target.ip} ({reason})",
            from_ip=current_ip,
            to_ip=target.ip,
            edge_id=target.id,
        )
        settings.active_edge_id = target.id
        settings.active_ip = target.ip
        changed = True
        msg = f"DNS سوئیچ شد → {target.ip}"
    else:
        settings.active_edge_id = target.id
        settings.active_ip = target.ip

    settings.last_ok = True
    settings.last_error = ""
    await db.commit()
    return {
        "ok": True,
        "message": msg,
        "changed": changed,
        "active_ip": settings.active_ip,
        "active_edge_id": settings.active_edge_id,
        "healthy": [e.ip for e in healthy_ranked],
    }


async def tick() -> dict[str, Any]:
    """Background entrypoint."""
    async with AsyncSessionLocal() as db:
        try:
            await ensure_seeded(db)
            settings = await _get_settings(db)
            if not settings.auto_failover:
                return {"ok": True, "skipped": True, "reason": "auto_off"}
            if not (settings.api_token or "").strip():
                return {"ok": True, "skipped": True, "reason": "no_token"}
            # Ensure zone/record lazily once
            if not settings.zone_id or not settings.record_id:
                resolved = _resolve_zone_and_record(settings)
                if not resolved.get("ok"):
                    settings.last_error = str(resolved.get("message") or "")
                    settings.last_ok = False
                    await db.commit()
                    return {"ok": False, "message": settings.last_error}
                await db.commit()
            return await run_health_cycle(db, reason="auto")
        except Exception as exc:  # noqa: BLE001
            logger.exception("tunnel_cluster tick")
            try:
                await db.rollback()
            except Exception:  # noqa: BLE001
                pass
            return {"ok": False, "message": str(exc)[:200]}
