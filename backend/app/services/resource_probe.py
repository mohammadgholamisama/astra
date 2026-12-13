"""Linux host readings for both Astra and its lightweight worker package."""
import asyncio
import socket
import time
from pathlib import Path
from urllib.parse import urlsplit


def http_target(base_url):
    url = urlsplit(base_url)
    if not url.hostname or url.scheme not in ("http", "https"):
        raise ValueError("Invalid HTTP target")
    port = url.port
    return url.hostname, port if port is not None else (443 if url.scheme == "https" else 80)


async def tcp_latency(host, port):
    """Time a fresh TCP handshake from this host, excluding DNS and API work."""
    loop = asyncio.get_running_loop()
    result = {"ping_ms": None, "ping_port": port}
    try:
        async with asyncio.timeout(3):
            addresses = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)

            async def connect(info):
                family, socktype, proto, _, address = info
                with socket.socket(family, socktype, proto) as sock:
                    sock.setblocking(False)
                    start = time.perf_counter()
                    await loop.sock_connect(sock, address)
                    return round((time.perf_counter() - start) * 1000, 1)

            attempts = [asyncio.create_task(connect(info)) for info in addresses[:4]]
            try:
                for attempt in asyncio.as_completed(attempts):
                    try:
                        result["ping_ms"] = await attempt
                        return result
                    except OSError:
                        continue
                result["ping_error"] = "اتصال TCP برقرار نشد"
            finally:
                for attempt in attempts:
                    attempt.cancel()
                await asyncio.gather(*attempts, return_exceptions=True)
    except socket.gaierror:
        result["ping_error"] = "نام میزبان در DNS پیدا نشد"
    except TimeoutError:
        result["ping_error"] = "مهلت اتصال TCP تمام شد"
    except OSError:
        result["ping_error"] = "اتصال TCP برقرار نشد"
    return result


class MissingResourceStats(ValueError):
    """The panel answered but did not expose counters."""


async def panel_resources(adapter, kind):
    if kind == "sanaei":
        response = await adapter._request("GET", "panel/api/server/status", timeout=6)
        response.raise_for_status()
        obj = response.json()["obj"]
        return dict(cpu_usage=obj["cpu"], mem_total=obj["mem"]["total"],
                    mem_used=obj["mem"]["current"])
    paths = ("/api/system/resources", "/api/system") if kind == "pasarguard" else ("/api/system",)
    fields = ("cpu_usage", "mem_total", "mem_used")
    client, headers = await adapter._authed()
    restricted = False
    for path in paths:
        response = await client.get(path, headers=headers, timeout=6)
        if response.status_code == 401:
            from app.adapters.marzban import _TOKEN_CACHE
            _TOKEN_CACHE.pop(adapter._cache_key(), None)
            adapter._token = None
            client, headers = await adapter._authed()
            response = await client.get(path, headers=headers, timeout=6)
        if path != paths[-1] and response.status_code in (403, 404, 405):
            restricted = response.status_code == 403
            continue
        response.raise_for_status()
        data = response.json()
        if all(data.get(key) is not None for key in fields):
            return {key: float(data[key]) for key in fields}
    raise MissingResourceStats(restricted)


def linux_resources():
    def ticks():
        values = list(map(int, Path("/proc/stat").read_text().splitlines()[0].split()[1:9]))
        return sum(values), values[3] + values[4]

    total, idle = ticks()
    time.sleep(0.5)
    end, idle_end = ticks()
    memory = {line.split(":")[0]: int(line.split()[1]) for line in
              Path("/proc/meminfo").read_text().splitlines() if ":" in line}
    return {
        "cpu_usage": 100 * (1 - (idle_end - idle) / (end - total)),
        "mem_total": memory["MemTotal"] * 1024,
        "mem_used": (memory["MemTotal"] - memory["MemAvailable"]) * 1024,
    }
