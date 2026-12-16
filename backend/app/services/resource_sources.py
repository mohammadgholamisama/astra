import asyncio
import ipaddress
import shlex
import time
from urllib.parse import urlsplit

import httpx
from sqlalchemy import select

from app.adapters import get_adapter
from app.core.database import AsyncSessionLocal
from app.models import Panel, WorkerNode
from app.models.tunnel_cluster import TunnelClusterEdge
from app.services import sub_cluster
from app.services.resource_probe import (
    MissingResourceStats, http_target, linux_resources, panel_resources, tcp_latency,
)

# Average CPU over three seconds in a single SSH connection.
_EDGE_SAMPLE = r"""
read_cpu() { awk '/^cpu /{print $2+$3+$4+$5+$6+$7+$8+$9,$5+$6;exit}' /proc/stat; }
read t i < <(read_cpu)
sleep 3
read u j < <(read_cpu)
awk -v dt="$((u-t))" -v di="$((j-i))" '
/^MemTotal:/ {t=$2}
/^MemAvailable:/ {a=$2}
END {if(dt>0 && t>0 && a>0) print 100*(dt-di)/dt, t*1024, (t-a)*1024}' /proc/meminfo
"""


def edge_command(ip):
    ip = str(ipaddress.ip_address(ip))
    script = _EDGE_SAMPLE
    if ip != sub_cluster.JUMP_HOST:
        edge = next((e for e in sub_cluster.edges_public() if e["ip"] == ip), None)
        password = sub_cluster._edge_password(edge["id"]) if edge else ""
        if not password:
            raise ValueError("اطلاعات اتصال کلاستر موجود نیست")
        script = (
            "sshpass -d 3 ssh -o StrictHostKeyChecking=yes -o ConnectTimeout=5 "
            f"root@{ip} bash -s 3<<<{shlex.quote(password)} <<'PROBE'\n"
            + _EDGE_SAMPLE + "\nPROBE\n"
        )
    return script


def collect_edges(edges):
    """Share one connection to the jump host and return results per edge."""
    jobs = []
    rows = {}
    for edge in edges:
        key = f"cluster-{edge.id}"
        rows[key] = dict(key=key, kind="cluster", name=edge.name, host=edge.ip)
        try:
            command = edge_command(edge.ip)
        except ValueError:
            rows[key]["error"] = "تنظیمات اتصال این عضو کلاستر ناقص است"
            continue
        jobs.append(f"""(
result=$(timeout 10s bash -s <<'METRICS'
{command}
METRICS
)
printf '%s %s\n' {shlex.quote(key)} "$result"
) 2>/dev/null &""")
    if jobs:
        script = "\n".join([*jobs, "wait"])
        code, stdout, detail = sub_cluster._ssh_jump(script, timeout=16)
        if code == 255 and "Permission denied" not in detail:
            code, stdout, detail = sub_cluster._ssh_jump(script, timeout=16)
        for line in stdout.splitlines():
            parts = line.split()
            if len(parts) != 4 or parts[0] not in rows:
                continue
            try:
                row = parse_resources(dict(zip(("cpu_usage", "mem_total", "mem_used"), parts[1:])))
                rows[parts[0]].update(row)
            except ValueError:
                pass
        if "No route to host" in detail or "Network is unreachable" in detail:
            error = "آسترا مسیر شبکه به SSH میزبان واسط کلاستر ندارد"
        elif "Permission denied" in detail:
            error = "دسترسی SSH به میزبان واسط کلاستر رد شد"
        elif code:
            error = "اتصال SSH به میزبان واسط کلاستر برقرار نشد"
        else:
            error = "آمار این عضو از مسیر SSH دریافت نشد"
        for row in rows.values():
            if "cpu" not in row:
                row.setdefault("error", error)
    for row in rows.values():
        row["time"] = int(time.time())
    return list(rows.values())


async def panel_read(panel):
    if panel.type.value == "astra":
        return await asyncio.to_thread(linux_resources)
    adapter = get_adapter(panel)
    local = getattr(adapter, "_local", adapter)
    try:
        return await panel_resources(local, panel.type.value)
    finally:
        await local.close()


def parse_resources(data):
    cpu = float(data["cpu_usage"])
    used = float(data["mem_used"])
    total = float(data["mem_total"])
    if not (0 <= cpu <= 100 and 0 <= used <= total and total > 0):
        raise ValueError("Invalid resource counters")
    return dict(cpu=round(cpu, 2), ram=round(100 * used / total, 2),
                used=round(used / 2**30, 2), total=round(total / 2**30, 2))


def panel_metrics_error(error):
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        if status in (401, 403):
            try:
                body = error.response.json()
            except ValueError:
                body = None
            if isinstance(body, dict) and body.get("detail") == "Permission denied: system.read":
                return "مجوز system.read برای آمار منابع لازم است"
            return f"دسترسی به آمار منابع رد شد (HTTP {status})"
        if status == 404:
            return "مسیر آمار منابع در پنل پیدا نشد (HTTP 404)"
        return f"درخواست آمار منابع ناموفق بود (HTTP {status})"
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return "مهلت دریافت آمار منابع تمام شد"
    if isinstance(error, MissingResourceStats):
        if error.args and error.args[0]:
            return "پنل پاسخ داد، اما حساب فعلی به شمارنده‌های CPU و RAM دسترسی ندارد"
        return "پنل پاسخ داد، اما مقدار CPU یا RAM خالی است"
    if isinstance(error, (KeyError, TypeError, ValueError)):
        return "پنل آمار معتبر CPU و RAM برنگرداند"
    return "دریافت آمار منابع از پنل ناموفق بود"


async def read_panel_metrics(panel, worker_read=None, *, direct_timeout=5):
    # Give Astra's direct path a full budget even if the worker has a slow route.
    try:
        async with asyncio.timeout(direct_timeout):
            return parse_resources(await panel_read(panel))
    except Exception as direct_error:
        if worker_read is not None:
            try:
                async with asyncio.timeout(8):
                    return parse_resources(await worker_read())
            except Exception:
                pass
        return {"error": panel_metrics_error(direct_error)}


def connection_target(kind, item):
    if kind == "cluster":
        return item.ip, next(iter(item.health_ports or (443,)))
    return http_target(item.base_url)


async def collect_connections(kind, items):
    semaphore = asyncio.Semaphore(12)
    targets = {}
    invalid = {}
    for item in items:
        key = f"{kind}-{item.id}"
        try:
            host, port = connection_target(kind, item)
            port = int(port)
            if not host or not 1 <= port <= 65535:
                raise ValueError
            targets[key] = (host, port)
        except (ValueError, TypeError):
            invalid[key] = {"ping_ms": None, "ping_error": "آدرس اتصال نامعتبر است"}

    async def probe(target):
        async with semaphore:
            return await tcp_latency(*target)

    unique = list(dict.fromkeys(targets.values()))
    results = dict(zip(unique, await asyncio.gather(*(probe(target) for target in unique))))
    return {**invalid, **{key: results[target] for key, target in targets.items()}}


async def collect_worker_connections(panels, workers):
    routes = {w.id: w for w in workers}
    groups = {}
    results = {}
    targets = {}
    for panel in panels:
        worker = routes.get(panel.worker_id)
        if worker is None:
            results[panel.id] = dict(worker_ping_ms=None, worker_ping_error=(
                "ورکر فعال در دسترس نیست" if panel.worker_id else "ورکر اختصاص داده نشده"
            ))
        else:
            results[panel.id] = dict(worker_name=worker.name, worker_ping_ms=None,
                                     worker_ping_error="پینگ از ورکر دریافت نشد")
            try:
                targets[panel.id] = http_target(panel.base_url)
            except ValueError:
                results[panel.id]["worker_ping_error"] = "آدرس اتصال نامعتبر است"
                continue
            groups.setdefault(worker.id, []).append(panel.id)
    if not groups:
        return results
    async with httpx.AsyncClient(timeout=5) as client:
        async def sample(worker, ids):
            token = (worker.meta or {}).get("agent_token")
            if not token:
                return
            for offset in range(0, len(ids), 32):
                batch = ids[offset:offset+32]
                try:
                    response = await client.get(
                        worker.base_url.rstrip("/") + "/v1/panel-pings",
                        params=[("panel_id", pid) for pid in batch],
                        headers={"Authorization": f"Bearer {token}"},
                    )
                    response.raise_for_status()
                    readings = response.json()
                except (httpx.HTTPError, ValueError):
                    continue
                if not isinstance(readings, dict):
                    continue
                for pid in batch:
                    reading = readings.get(str(pid))
                    if not isinstance(reading, dict) or "ping_ms" not in reading:
                        results[pid]["worker_ping_error"] = "پنل در فهرست ورکر نیست"
                        continue
                    if (reading.get("host"), reading.get("ping_port")) != targets[pid]:
                        results[pid]["worker_ping_error"] = "آدرس پنل در ورکر هنوز همگام نشده"
                        continue
                    results[pid].update(worker_ping_ms=reading["ping_ms"],
                                        worker_ping_port=reading.get("ping_port"),
                                        worker_ping_error=reading.get("ping_error"))

        await asyncio.gather(*(sample(routes[wid], ids) for wid, ids in groups.items()))
    return results


async def collect(kind, *, item_id=None):
    async with AsyncSessionLocal() as db:
        model = {"cluster": TunnelClusterEdge, "worker": WorkerNode, "panel": Panel}[kind]
        enabled = model.enabled if kind == "cluster" else model.is_active
        query = select(model).where(enabled).order_by(model.id)
        if item_id is not None:
            query = query.where(model.id == item_id)
        items = (await db.scalars(query)).all()
        workers = []
        if kind == "panel" and any(item.worker_id for item in items):
            worker_ids = {item.worker_id for item in items if item.worker_id}
            workers = (await db.scalars(select(WorkerNode).where(
                WorkerNode.is_active, WorkerNode.id.in_(worker_ids),
            ))).all()
        db.expunge_all()

    rows, connections, worker_connections = await asyncio.gather(
        collect_resources(kind, items, workers, item_id=item_id),
        collect_connections(kind, items),
        collect_worker_connections(items if kind == "panel" else (), workers),
    )
    for row in rows:
        row.update(connections[row["key"]])
        if kind == "panel":
            row.update(worker_connections[int(row["key"].removeprefix("panel-"))])
    return rows


async def collect_resources(kind, items, workers, *, item_id):
    if kind == "cluster":
        return await asyncio.to_thread(collect_edges, items)

    sem = asyncio.Semaphore(12)
    routes = {w.id: w for w in workers}
    async with httpx.AsyncClient(timeout=7) as client:
        async def worker_read(worker, panel_id=None):
            token = (worker.meta or {}).get("agent_token")
            if not token:
                raise ValueError("توکن ورکر موجود نیست")
            res = await client.get(
                worker.base_url.rstrip("/") + "/v1/resources",
                params={"panel_id": panel_id} if panel_id else {},
                headers={"Authorization": f"Bearer {token}"},
            )
            res.raise_for_status()
            return res.json()

        async def sample(kind, item):
            host = item.ip if kind == "cluster" else urlsplit(item.base_url).hostname
            row = dict(key=f"{kind}-{item.id}", kind=kind, name=item.name, host=host or "")
            async with sem:
                try:
                    if kind == "panel":
                        worker = routes.get(item.worker_id)
                        fallback = None
                        if worker and item.type.value != "astra":
                            async def fallback():
                                return await worker_read(worker, item.id)
                        row.update(await read_panel_metrics(
                            item, fallback, direct_timeout=10 if item_id is not None else 5
                        ))
                    else:
                        async with asyncio.timeout(12):
                            data = await worker_read(item)
                        row.update(parse_resources(data))
                except httpx.HTTPStatusError as exc:
                    row["error"] = f"HTTP {exc.response.status_code}"
                except (KeyError, TypeError, ValueError):
                    row["error"] = "آمار معتبر در دسترس نیست"
                except Exception:
                    row["error"] = "خطای اتصال یا احراز هویت"
            row["time"] = int(time.time())
            return row

        return await asyncio.gather(*(sample(kind, item) for item in items))
