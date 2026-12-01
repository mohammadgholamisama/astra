"""Iran sub-edge cluster: status, deep probes, Cloudflare Load Balancing sync."""

from __future__ import annotations

import json
import logging
import os
import socket
import ssl
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

import httpx

from app.services import site_settings as site_svc

logger = logging.getLogger(__name__)

DOMAIN_DEFAULT = "sub.vokqem.ir"
JUMP_HOST = (os.environ.get("ASTRA_SUB_EDGE_HOST") or "5.202.8.221").strip()


def _jump_key() -> str:
    for candidate in (
        (os.environ.get("ASTRA_SUB_RTUNNEL_KEY") or "").strip(),
        "/opt/astra/data/ssh/astra_sub_rtunnel",
        "/root/.ssh/astra_sub_rtunnel",
    ):
        if candidate and Path(candidate).is_file():
            return candidate
    return "/opt/astra/data/ssh/astra_sub_rtunnel"
MASTER_TUNNEL_UNIT = "astra-sub-rtunnel"
EDGES_PATH = Path(
    os.environ.get("ASTRA_SUB_CLUSTER_EDGES") or "/opt/astra/data/sub_cluster_edges.json"
)
CF_STATE_PATH = Path(
    os.environ.get("ASTRA_SUB_CLUSTER_CF") or "/opt/astra/data/sub_cluster_cf.json"
)

DEFAULT_EDGES: list[dict[str, Any]] = [
    {
        "id": "primary",
        "name": "پیشگامان",
        "ip": "5.202.8.221",
        "role": "reverse",
        "dc": "دیتاسنتر پیشگامان",
    },
    {
        "id": "sepehr",
        "name": "سپهر سبز",
        "ip": "194.48.198.250",
        "role": "outbound",
        "dc": "دیتاسنتر سپهر",
    },
    {
        "id": "respina",
        "name": "رسپینا",
        "ip": "45.144.17.110",
        "role": "outbound",
        "dc": "دیتاسنتر رسپینا",
    },
    {
        "id": "fanava",
        "name": "فن‌آوا",
        "ip": "91.217.166.47",
        "role": "outbound",
        "dc": "دیتاسنتر فن‌آوا",
    },
]


def _run(cmd: list[str], timeout: float = 30) -> tuple[int, str, str]:
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False)
        return (
            int(p.returncode),
            (p.stdout or b"").decode("utf-8", "replace"),
            (p.stderr or b"").decode("utf-8", "replace"),
        )
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except Exception as exc:  # noqa: BLE001
        return 1, "", str(exc)


def _systemctl_is(state: str, unit: str) -> str:
    code, out, _ = _run(["systemctl", f"is-{state}", unit], timeout=8)
    return (out or "").strip() if code == 0 else (out or "").strip() or "unknown"


def domain() -> str:
    return site_svc.extract_hostname(site_svc.get_sub_base_url()) or DOMAIN_DEFAULT


def _load_edges_file() -> list[dict[str, Any]]:
    try:
        if EDGES_PATH.is_file():
            raw = json.loads(EDGES_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, list) and raw:
                return raw
            if isinstance(raw, dict) and isinstance(raw.get("edges"), list):
                return raw["edges"]
    except Exception as exc:  # noqa: BLE001
        logger.warning("sub_cluster edges load: %s", exc)
    return []


def edges_public() -> list[dict[str, Any]]:
    """Edges for UI — never include passwords."""
    file_edges = {str(e.get("id") or e.get("ip")): e for e in _load_edges_file()}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for base in DEFAULT_EDGES:
        eid = str(base["id"])
        merged = {**base, **{k: v for k, v in (file_edges.get(eid) or {}).items() if k != "password"}}
        out.append(
            {
                "id": merged["id"],
                "name": merged.get("name") or eid,
                "ip": merged.get("ip") or "",
                "role": merged.get("role") or "outbound",
                "dc": merged.get("dc") or "",
            }
        )
        seen.add(eid)
    for eid, e in file_edges.items():
        if eid in seen:
            continue
        out.append(
            {
                "id": eid,
                "name": e.get("name") or eid,
                "ip": e.get("ip") or "",
                "role": e.get("role") or "outbound",
                "dc": e.get("dc") or "",
            }
        )
    return out


def _edge_password(edge_id: str) -> str:
    for e in _load_edges_file():
        if str(e.get("id")) == edge_id:
            return str(e.get("password") or "")
    return ""


def _tcp_probe(host: str, port: int, timeout: float = 4.0) -> dict[str, Any]:
    t0 = time.time()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return {
                "ok": True,
                "latency_ms": int((time.time() - t0) * 1000),
                "error": "",
            }
    except OSError as exc:
        return {
            "ok": False,
            "latency_ms": int((time.time() - t0) * 1000),
            "error": str(exc)[:160],
        }


def _https_health(ip: str, host: str, timeout: float = 8.0) -> dict[str, Any]:
    """HTTPS GET /health via origin IP with correct SNI (curl --resolve)."""
    t0 = time.time()
    out_path = f"/tmp/astra-cluster-health-{ip.replace('.', '_')}.out"
    # curl --resolve forces TCP to IP while SNI/Host stay on the real hostname
    # (required for Iran primary stream/SNI routing).
    code, out, err = _run(
        [
            "curl",
            "-sk",
            "--connect-timeout",
            str(max(2, int(timeout // 2))),
            "--max-time",
            str(int(timeout)),
            "-o",
            out_path,
            "-w",
            "%{http_code}",
            "--resolve",
            f"{host}:443:{ip}",
            f"https://{host}/health",
        ],
        timeout=timeout + 2,
    )
    ms = int((time.time() - t0) * 1000)
    http_code = 0
    try:
        http_code = int((out or "").strip() or "0")
    except ValueError:
        http_code = 0
    body = ""
    try:
        body = Path(out_path).read_text(encoding="utf-8", errors="replace")[:120]
    except OSError:
        body = ""
    ok = code == 0 and http_code == 200
    return {
        "ok": ok,
        "http_code": http_code,
        "latency_ms": ms,
        "body_preview": body,
        "error": "" if ok else ((err or out or f"http {http_code}")[:200]),
    }


def _tls_cert_ok(ip: str, host: str, timeout: float = 6.0) -> dict[str, Any]:
    t0 = time.time()
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((ip, 443), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=host) as ssock:
                cert = ssock.getpeercert()
                ms = int((time.time() - t0) * 1000)
                subject = dict(x[0] for x in (cert or {}).get("subject", ()))
                cn = subject.get("commonName") or ""
                sans = []
                for typ, val in (cert or {}).get("subjectAltName", ()) or ():
                    if typ == "DNS":
                        sans.append(val)
                ok = host in sans or cn == host or any(
                    s.startswith("*.") and host.endswith(s[1:]) for s in sans
                )
                return {
                    "ok": bool(ok),
                    "latency_ms": ms,
                    "cn": cn,
                    "sans": sans[:8],
                    "error": "" if ok else "hostname mismatch",
                }
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "latency_ms": int((time.time() - t0) * 1000),
            "cn": "",
            "sans": [],
            "error": str(exc)[:200],
        }


def _is_cloudflare_ipv4(ip: str) -> bool:
    try:
        parts = [int(x) for x in ip.split(".")]
        if len(parts) != 4:
            return False
    except ValueError:
        return False
    a, b = parts[0], parts[1]
    return (
        (a == 1 and b in (0, 1))
        or (a == 104 and 16 <= b <= 27)
        or (a == 172 and 64 <= b <= 67)
        or (a == 188 and b == 114)
        or (a == 173 and 245 <= b <= 247)
    )


def _dns_a(host: str) -> dict[str, Any]:
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        ips = sorted({i[4][0] for i in infos if ":" not in i[4][0]})
        proxied = bool(ips) and all(_is_cloudflare_ipv4(ip) for ip in ips)
        return {"ok": bool(ips), "ips": ips, "proxied": proxied, "error": ""}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "ips": [], "proxied": False, "error": str(exc)[:160]}


def _ssh_jump(remote_bash: str, timeout: float = 25) -> tuple[int, str, str]:
    key = _jump_key()
    if not Path(key).is_file():
        return 1, "", f"missing jump key {key}"
    return _run_ssh_stdin(
        [
            "ssh",
            "-i",
            key,
            "-o",
            "BatchMode=yes",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "ConnectTimeout=10",
            "-o",
            "StrictHostKeyChecking=accept-new",
            "-o",
            "UserKnownHostsFile=/opt/astra/data/ssh/known_hosts",
            f"root@{JUMP_HOST}",
            "bash",
            "-s",
        ],
        remote_bash,
        timeout=timeout,
    )


def _run_ssh_stdin(cmd: list[str], stdin_data: str, timeout: float = 30) -> tuple[int, str, str]:
    try:
        p = subprocess.run(
            cmd,
            input=stdin_data.encode("utf-8"),
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        return (
            int(p.returncode),
            (p.stdout or b"").decode("utf-8", "replace"),
            (p.stderr or b"").decode("utf-8", "replace"),
        )
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except Exception as exc:  # noqa: BLE001
        return 1, "", str(exc)


def _deep_probe_primary() -> dict[str, Any]:
    script = r"""
set +e
echo NGINX=$(systemctl is-active nginx 2>/dev/null)
echo LISTEN443=$(ss -lntp 2>/dev/null | grep -c ':443' || true)
echo TUNNEL=$(curl -s -o /dev/null -w '%{http_code}' --connect-timeout 3 --max-time 6 http://127.0.0.1:18081/health)
echo LOCALHTTPS=$(curl -sk -o /dev/null -w '%{http_code}' --connect-timeout 3 --max-time 8 --resolve sub.vokqem.ir:443:127.0.0.1 https://sub.vokqem.ir/health)
"""
    code, out, err = _ssh_jump(script, timeout=30)
    parsed = _parse_kv(out)
    tunnel_code = str(parsed.get("TUNNEL") or "0")
    https_code = str(parsed.get("LOCALHTTPS") or "0")
    ok = (
        code == 0
        and parsed.get("NGINX") == "active"
        and int(parsed.get("LISTEN443") or 0) > 0
        and tunnel_code == "200"
        and https_code == "200"
    )
    return {
        "ok": ok,
        "nginx": parsed.get("NGINX") or "unknown",
        "listen_443": int(parsed.get("LISTEN443") or 0) > 0,
        "tunnel_http": tunnel_code,
        "local_https": https_code,
        "error": "" if ok else (err or out or "deep probe failed")[:220],
        "raw": out[-400:],
    }


def _deep_probe_via_jump(ip: str, password: str) -> dict[str, Any]:
    if not password:
        return {
            "ok": False,
            "nginx": "unknown",
            "listen_443": False,
            "tunnel_http": "0",
            "local_https": "0",
            "error": "password not configured on master",
            "raw": "",
        }
    # Quote password for remote jump shell
    qpass = password.replace("'", "'\\''")
    remote = f"""
set +e
command -v sshpass >/dev/null || apt-get install -y -qq sshpass >/dev/null 2>&1
sshpass -p '{qpass}' ssh -o StrictHostKeyChecking=accept-new -o ConnectTimeout=12 root@{ip} bash -s <<'EDGE'
set +e
echo NGINX=$(systemctl is-active nginx 2>/dev/null)
echo EDGE_TUN=$(systemctl is-active astra-edge-to-master 2>/dev/null)
echo LISTEN443=$(ss -lntp 2>/dev/null | grep -c ':443' || true)
echo TUNNEL=$(curl -s -o /dev/null -w '%{{http_code}}' --connect-timeout 3 --max-time 6 http://127.0.0.1:18081/health)
echo LOCALHTTPS=$(curl -sk -o /dev/null -w '%{{http_code}}' --connect-timeout 3 --max-time 8 --resolve sub.vokqem.ir:443:127.0.0.1 https://sub.vokqem.ir/health)
EDGE
"""
    code, out, err = _ssh_jump(remote, timeout=45)
    parsed = _parse_kv(out)
    tunnel_code = str(parsed.get("TUNNEL") or "0")
    https_code = str(parsed.get("LOCALHTTPS") or "0")
    ok = (
        code == 0
        and parsed.get("NGINX") == "active"
        and int(parsed.get("LISTEN443") or 0) > 0
        and tunnel_code == "200"
        and https_code == "200"
    )
    return {
        "ok": ok,
        "nginx": parsed.get("NGINX") or "unknown",
        "edge_tunnel_unit": parsed.get("EDGE_TUN") or "unknown",
        "listen_443": int(parsed.get("LISTEN443") or 0) > 0,
        "tunnel_http": tunnel_code,
        "local_https": https_code,
        "error": "" if ok else (err or out or "deep probe failed")[:220],
        "raw": out[-400:],
    }


def _parse_kv(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in (text or "").splitlines():
        if "=" in line:
            k, _, v = line.partition("=")
            k = k.strip()
            if k:
                out[k] = v.strip()
    return out


def _probe_one(edge: dict[str, Any], host: str, *, deep: bool) -> dict[str, Any]:
    ip = str(edge.get("ip") or "")
    eid = str(edge.get("id") or ip)
    tcp = _tcp_probe(ip, 443)
    https = _https_health(ip, host)
    cert = _tls_cert_ok(ip, host) if tcp.get("ok") else {
        "ok": False,
        "latency_ms": 0,
        "cn": "",
        "sans": [],
        "error": "tcp closed",
    }
    deep_res: dict[str, Any] | None = None
    if deep:
        if eid == "primary" or edge.get("role") == "reverse":
            deep_res = _deep_probe_primary()
        else:
            deep_res = _deep_probe_via_jump(ip, _edge_password(eid))

    checks = {
        "tcp_443": tcp,
        "https_health": https,
        "tls_cert": cert,
    }
    if deep_res is not None:
        checks["deep"] = deep_res

    public_ok = bool(tcp.get("ok") and https.get("ok") and cert.get("ok"))
    deep_ok = True if deep_res is None else bool(deep_res.get("ok"))
    overall = public_ok and deep_ok
    return {
        "id": eid,
        "name": edge.get("name") or eid,
        "ip": ip,
        "role": edge.get("role") or "",
        "dc": edge.get("dc") or "",
        "ok": overall,
        "public_ok": public_ok,
        "deep_ok": deep_ok if deep else None,
        "checks": checks,
        "tested_at": int(time.time()),
    }


def cluster_snapshot(*, deep: bool = True) -> dict[str, Any]:
    host = domain()
    edges = edges_public()
    dns = _dns_a(host)
    master_tunnel = {
        "unit": MASTER_TUNNEL_UNIT,
        "active": _systemctl_is("active", MASTER_TUNNEL_UNIT) == "active",
        "enabled": _systemctl_is("enabled", MASTER_TUNNEL_UNIT) == "enabled",
    }

    results: list[dict[str, Any]] = []
    # Parallel public probes; deep is heavier — still parallel but capped
    with ThreadPoolExecutor(max_workers=min(4, max(1, len(edges)))) as pool:
        futs = {
            pool.submit(_probe_one, e, host, deep=deep): e.get("id") for e in edges
        }
        for fut in as_completed(futs):
            try:
                results.append(fut.result())
            except Exception as exc:  # noqa: BLE001
                eid = futs[fut]
                results.append(
                    {
                        "id": eid,
                        "name": str(eid),
                        "ip": "",
                        "ok": False,
                        "error": str(exc)[:200],
                        "checks": {},
                    }
                )

    order = {e["id"]: i for i, e in enumerate(edges)}
    results.sort(key=lambda r: order.get(str(r.get("id")), 99))

    healthy = sum(1 for r in results if r.get("ok"))
    dns_ips = set(dns.get("ips") or [])
    edge_ips = {str(e.get("ip")) for e in edges if e.get("ip")}
    dns_cover = sorted(edge_ips & dns_ips)
    dns_missing = sorted(edge_ips - dns_ips)
    dns_extra = sorted(dns_ips - edge_ips)
    dns_proxied = bool(dns.get("proxied"))
    # When orange-cloud / LB is on, public DNS is CF anycast — that is OK.
    dns_ok = bool(dns_proxied) or (not dns_missing and bool(dns_cover))

    cf = cf_state_public()
    disabled = set(cf.get("disabled_edge_ids") or [])
    dns_origin = set(cf.get("dns_origin_ips") or [])
    for r in results:
        eid = str(r.get("id") or "")
        ip = str(r.get("ip") or "")
        r["dns_enabled"] = eid not in disabled
        r["in_dns"] = bool(ip and ip in dns_origin) if dns_origin else None

    return {
        "ok": healthy == len(results) and bool(results) and master_tunnel["active"],
        "domain": host,
        "tested_at": int(time.time()),
        "deep": deep,
        "summary": {
            "total": len(results),
            "healthy": healthy,
            "unhealthy": len(results) - healthy,
            "master_tunnel_active": master_tunnel["active"],
            "dns_disabled": len(disabled),
        },
        "master_tunnel": master_tunnel,
        "dns": {
            **dns,
            "expected_ips": sorted(edge_ips),
            "matched": dns_cover,
            "missing": [] if dns_proxied else dns_missing,
            "extra": dns_extra,
            "ok": dns_ok,
            "mode": "cloudflare_proxy" if dns_proxied else "direct_origins",
            "origin_ips": sorted(dns_origin),
        },
        "edges": results,
        "cloudflare": cf,
        "message": (
            f"{healthy}/{len(results)} لبه سالم"
            if results
            else "لبه‌ای تعریف نشده"
        ),
    }


# ── Cloudflare Load Balancing ──────────────────────────────────────────────


def _cf_state_raw() -> dict[str, Any]:
    try:
        if CF_STATE_PATH.is_file():
            return json.loads(CF_STATE_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        pass
    return {}


def _cf_save(state: dict[str, Any]) -> None:
    CF_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    CF_STATE_PATH.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    try:
        os.chmod(CF_STATE_PATH, 0o600)
    except OSError:
        pass


def cf_state_public() -> dict[str, Any]:
    st = _cf_state_raw()
    token = (st.get("api_token") or os.environ.get("CF_API_TOKEN") or "").strip()
    disabled = [str(x) for x in (st.get("disabled_edge_ids") or []) if x]
    return {
        "token_set": bool(token),
        "token_masked": (token[:4] + "…" + token[-4:]) if len(token) >= 10 else ("***" if token else ""),
        "zone_id": st.get("zone_id") or "",
        "account_id": st.get("account_id") or "",
        "monitor_id": st.get("monitor_id") or "",
        "pool_id": st.get("pool_id") or "",
        "lb_id": st.get("lb_id") or "",
        "lb_name": st.get("lb_name") or "",
        "proxied": bool(st.get("proxied", True)),
        "last_sync_at": st.get("last_sync_at"),
        "last_error": st.get("last_error") or "",
        "last_ok": st.get("last_ok"),
        "pool_health": st.get("pool_health"),
        # Free failover via DNS A-record sync (no Load Balancing purchase)
        "dns_failover_auto": bool(st.get("dns_failover_auto", True)),
        "disabled_edge_ids": disabled,
        "dns_origin_ips": list(st.get("dns_origin_ips") or []),
        "dns_failover_message": st.get("dns_failover_message") or "",
        "dns_failover_at": st.get("dns_failover_at"),
    }


def save_cf_token(token: str) -> dict[str, Any]:
    st = _cf_state_raw()
    tok = (token or "").strip()
    if tok:
        st["api_token"] = tok
    elif "api_token" in st:
        # empty string clears
        st.pop("api_token", None)
    st["last_error"] = ""
    _cf_save(st)
    return cf_state_public()


def _cf_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }


def _cf_token() -> str:
    st = _cf_state_raw()
    return (st.get("api_token") or os.environ.get("CF_API_TOKEN") or "").strip()


def ensure_cloudflare_lb(*, token: str | None = None) -> dict[str, Any]:
    """Create/update HTTPS monitor + pool + LB for sub domain (proxied)."""
    tok = (token or "").strip() or _cf_token()
    if not tok:
        return {
            "ok": False,
            "message": "توکن Cloudflare را وارد کنید (مجوز Load Balancing + Zone DNS Edit)",
            "cloudflare": cf_state_public(),
        }

    host = domain()
    zone_name = ".".join(host.split(".")[-2:]) if host.count(".") >= 1 else host
    edges = edges_public()
    origins = [
        {"name": str(e["id"]), "address": str(e["ip"]), "enabled": True, "weight": 1}
        for e in edges
        if e.get("ip")
    ]
    if len(origins) < 2:
        return {"ok": False, "message": "حداقل دو لبه لازم است", "cloudflare": cf_state_public()}

    st = _cf_state_raw()
    st["api_token"] = tok
    notes: list[str] = []

    try:
        with httpx.Client(timeout=45.0) as client:
            # verify token
            vr = client.get(
                "https://api.cloudflare.com/client/v4/user/tokens/verify",
                headers=_cf_headers(tok),
            )
            vj = vr.json()
            if not vj.get("success"):
                st["last_ok"] = False
                st["last_error"] = "توکن نامعتبر است"
                _cf_save(st)
                return {"ok": False, "message": "توکن Cloudflare نامعتبر است", "cloudflare": cf_state_public()}

            # zone
            zr = client.get(
                "https://api.cloudflare.com/client/v4/zones",
                headers=_cf_headers(tok),
                params={"name": zone_name},
            )
            zj = zr.json()
            zones = (zj.get("result") or []) if zj.get("success") else []
            if not zones:
                st["last_ok"] = False
                st["last_error"] = f"زون {zone_name} پیدا نشد"
                _cf_save(st)
                return {
                    "ok": False,
                    "message": f"زون {zone_name} با این توکن پیدا نشد",
                    "cloudflare": cf_state_public(),
                }
            zone = zones[0]
            zone_id = zone["id"]
            account_id = (zone.get("account") or {}).get("id") or ""
            st["zone_id"] = zone_id
            st["account_id"] = account_id

            # monitor — interval depends on CF plan; [1,1]/[0,0] usually = LB not subscribed
            monitor_id = st.get("monitor_id") or ""
            mj: dict[str, Any] = {}
            mr = None
            last_mon_err = ""
            for interval in (60, 15, 10, 1):
                monitor_body = {
                    "type": "https",
                    "description": f"Astra sub cluster {host}",
                    "method": "GET",
                    "path": "/health",
                    "header": {"Host": [host]},
                    "expected_codes": "200",
                    "timeout": 5,
                    "retries": 2,
                    "interval": interval,
                    "follow_redirects": False,
                    "allow_insecure": False,
                }
                if monitor_id:
                    mr = client.put(
                        f"https://api.cloudflare.com/client/v4/accounts/{account_id}/load_balancers/monitors/{monitor_id}",
                        headers=_cf_headers(tok),
                        json=monitor_body,
                    )
                    mj = mr.json()
                    if mr.status_code == 404 or not mj.get("success"):
                        monitor_id = ""
                        last_mon_err = _cf_err(mj) or mr.text[:200]
                    else:
                        break
                if not monitor_id:
                    mr = client.post(
                        f"https://api.cloudflare.com/client/v4/accounts/{account_id}/load_balancers/monitors",
                        headers=_cf_headers(tok),
                        json=monitor_body,
                    )
                    mj = mr.json()
                    if mj.get("success"):
                        notes.append(f"monitor interval={interval}")
                        break
                    last_mon_err = _cf_err(mj) or mr.text[:200]
                    # keep trying other intervals for "not in range"
                    if "interval" not in last_mon_err.lower():
                        break
            if not mj.get("success"):
                err = last_mon_err or "monitor create failed"
                st["last_ok"] = False
                st["last_error"] = err
                _cf_save(st)
                hint = (
                    "این ارور معمولاً یعنی Load Balancing روی حساب Cloudflare فعال/خریداری نشده. "
                    "برو Cloudflare → Traffic → Load Balancing → Subscribe/Enable، "
                    "بعد دوباره «ساخت / همگام‌سازی LB» بزن."
                    if (
                        "interval is not in range" in err.lower()
                        or "[0, 0]" in err
                        or "[1, 1]" in err
                    )
                    else "اگر پلن Load Balancing فعال نیست، از Cloudflare → Load Balancing فعالش کنید"
                )
                return {
                    "ok": False,
                    "message": f"ساخت Monitor ناموفق: {err}",
                    "cloudflare": cf_state_public(),
                    "hint": hint,
                }
            monitor_id = (mj.get("result") or {}).get("id") or monitor_id
            st["monitor_id"] = monitor_id
            if "monitor" not in " ".join(notes):
                notes.append("monitor ok")

            # pool
            pool_body = {
                "name": "astra-sub-iran-edges",
                "description": f"Iran edges for {host}",
                "enabled": True,
                "minimum_origins": 1,
                "monitor": monitor_id,
                "origins": origins,
                "check_regions": ["ME", "EEU", "WEU", "ENAM"],
            }
            pool_id = st.get("pool_id") or ""
            if pool_id:
                pr = client.put(
                    f"https://api.cloudflare.com/client/v4/accounts/{account_id}/load_balancers/pools/{pool_id}",
                    headers=_cf_headers(tok),
                    json=pool_body,
                )
                if pr.status_code == 404 or not pr.json().get("success"):
                    # try find by name
                    pool_id = _cf_find_pool(client, tok, account_id, pool_body["name"]) or ""
                    if pool_id:
                        pr = client.put(
                            f"https://api.cloudflare.com/client/v4/accounts/{account_id}/load_balancers/pools/{pool_id}",
                            headers=_cf_headers(tok),
                            json=pool_body,
                        )
            if not pool_id:
                # search existing by name first
                pool_id = _cf_find_pool(client, tok, account_id, pool_body["name"]) or ""
                if pool_id:
                    pr = client.put(
                        f"https://api.cloudflare.com/client/v4/accounts/{account_id}/load_balancers/pools/{pool_id}",
                        headers=_cf_headers(tok),
                        json=pool_body,
                    )
                else:
                    pr = client.post(
                        f"https://api.cloudflare.com/client/v4/accounts/{account_id}/load_balancers/pools",
                        headers=_cf_headers(tok),
                        json=pool_body,
                    )
            pj = pr.json()
            if not pj.get("success"):
                err = _cf_err(pj) or pr.text[:200]
                st["last_ok"] = False
                st["last_error"] = err
                _cf_save(st)
                return {
                    "ok": False,
                    "message": f"ساخت Pool ناموفق: {err}",
                    "cloudflare": cf_state_public(),
                }
            pool_id = (pj.get("result") or {}).get("id") or pool_id
            st["pool_id"] = pool_id
            notes.append("pool ok")

            # load balancer
            lb_body = {
                "name": host,
                "fallback_pool": pool_id,
                "default_pools": [pool_id],
                "proxied": True,
                "ttl": 30,
                "steering_policy": "random",
                "session_affinity": "none",
                "description": "Astra sub Iran cluster failover",
            }
            lb_id = st.get("lb_id") or ""
            if lb_id:
                lr = client.put(
                    f"https://api.cloudflare.com/client/v4/zones/{zone_id}/load_balancers/{lb_id}",
                    headers=_cf_headers(tok),
                    json=lb_body,
                )
                if lr.status_code == 404 or not lr.json().get("success"):
                    lb_id = _cf_find_lb(client, tok, zone_id, host) or ""
                    if lb_id:
                        lr = client.put(
                            f"https://api.cloudflare.com/client/v4/zones/{zone_id}/load_balancers/{lb_id}",
                            headers=_cf_headers(tok),
                            json=lb_body,
                        )
            if not lb_id:
                lb_id = _cf_find_lb(client, tok, zone_id, host) or ""
                if lb_id:
                    lr = client.put(
                        f"https://api.cloudflare.com/client/v4/zones/{zone_id}/load_balancers/{lb_id}",
                        headers=_cf_headers(tok),
                        json=lb_body,
                    )
                else:
                    lr = client.post(
                        f"https://api.cloudflare.com/client/v4/zones/{zone_id}/load_balancers",
                        headers=_cf_headers(tok),
                        json=lb_body,
                    )
            lj = lr.json()
            if not lj.get("success"):
                err = _cf_err(lj) or lr.text[:200]
                st["last_ok"] = False
                st["last_error"] = err
                _cf_save(st)
                return {
                    "ok": False,
                    "message": f"ساخت Load Balancer ناموفق: {err}",
                    "cloudflare": cf_state_public(),
                    "hint": "Load Balancing باید در حساب Cloudflare فعال/خریداری شده باشد",
                }
            lb_id = (lj.get("result") or {}).get("id") or lb_id
            st["lb_id"] = lb_id
            st["lb_name"] = host
            st["proxied"] = True
            notes.append("lb ok")

            # pool health (best effort)
            hr = client.get(
                f"https://api.cloudflare.com/client/v4/accounts/{account_id}/load_balancers/pools/{pool_id}/health",
                headers=_cf_headers(tok),
            )
            hj = hr.json() if hr.status_code < 500 else {}
            if hj.get("success"):
                st["pool_health"] = hj.get("result")

        st["last_ok"] = True
        st["last_error"] = ""
        st["last_sync_at"] = int(time.time())
        _cf_save(st)
        return {
            "ok": True,
            "message": "Load Balancing کلودفلر آماده شد — ترافیک فقط به لبه‌های سالم می‌رود",
            "notes": notes,
            "cloudflare": cf_state_public(),
        }
    except Exception as exc:  # noqa: BLE001
        logger.exception("ensure_cloudflare_lb")
        st["last_ok"] = False
        st["last_error"] = str(exc)[:240]
        _cf_save(st)
        return {
            "ok": False,
            "message": f"خطا: {exc}",
            "cloudflare": cf_state_public(),
        }


def refresh_cf_health() -> dict[str, Any]:
    tok = _cf_token()
    st = _cf_state_raw()
    account_id = st.get("account_id") or ""
    pool_id = st.get("pool_id") or ""
    if not (tok and account_id and pool_id):
        return {"ok": False, "message": "LB هنوز ساخته نشده", "cloudflare": cf_state_public()}
    try:
        with httpx.Client(timeout=30.0) as client:
            hr = client.get(
                f"https://api.cloudflare.com/client/v4/accounts/{account_id}/load_balancers/pools/{pool_id}/health",
                headers=_cf_headers(tok),
            )
            hj = hr.json()
            if hj.get("success"):
                st["pool_health"] = hj.get("result")
                st["last_error"] = ""
                _cf_save(st)
                return {"ok": True, "message": "وضعیت health به‌روز شد", "cloudflare": cf_state_public()}
            return {
                "ok": False,
                "message": _cf_err(hj) or "خواندن health ناموفق",
                "cloudflare": cf_state_public(),
            }
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": str(exc)[:200], "cloudflare": cf_state_public()}


def _cf_err(payload: dict[str, Any]) -> str:
    errs = payload.get("errors") or []
    if not errs:
        return ""
    e0 = errs[0] if isinstance(errs[0], dict) else {"message": str(errs[0])}
    return str(e0.get("message") or e0)[:240]


def _cf_find_pool(client: httpx.Client, tok: str, account_id: str, name: str) -> str | None:
    r = client.get(
        f"https://api.cloudflare.com/client/v4/accounts/{account_id}/load_balancers/pools",
        headers=_cf_headers(tok),
    )
    j = r.json()
    for p in j.get("result") or []:
        if p.get("name") == name:
            return p.get("id")
    return None


def _cf_find_lb(client: httpx.Client, tok: str, zone_id: str, name: str) -> str | None:
    r = client.get(
        f"https://api.cloudflare.com/client/v4/zones/{zone_id}/load_balancers",
        headers=_cf_headers(tok),
    )
    j = r.json()
    for lb in j.get("result") or []:
        if lb.get("name") == name:
            return lb.get("id")
    return None


# ── Free DNS failover (no Load Balancing purchase) ─────────────────────────


def set_dns_failover_auto(enabled: bool) -> dict[str, Any]:
    st = _cf_state_raw()
    st["dns_failover_auto"] = bool(enabled)
    _cf_save(st)
    return {
        "ok": True,
        "message": "failover خودکار DNS روشن شد" if enabled else "failover خودکار DNS خاموش شد",
        "cloudflare": cf_state_public(),
    }


def set_edge_dns_enabled(edge_id: str, *, enabled: bool) -> dict[str, Any]:
    """Manually include/exclude an Iran edge from Cloudflare DNS A records."""
    eid = str(edge_id or "").strip()
    known = {str(e["id"]) for e in edges_public()}
    if eid not in known:
        return {"ok": False, "message": f"لبه ناشناخته: {eid}", "cloudflare": cf_state_public()}
    st = _cf_state_raw()
    disabled = {str(x) for x in (st.get("disabled_edge_ids") or []) if x}
    if enabled:
        disabled.discard(eid)
    else:
        disabled.add(eid)
    # Never disable all edges — keep at least one in DNS
    if len(disabled) >= len(known):
        return {
            "ok": False,
            "message": "حداقل یک لبه باید در DNS بماند",
            "cloudflare": cf_state_public(),
        }
    st["disabled_edge_ids"] = sorted(disabled)
    _cf_save(st)
    sync = sync_origin_dns(reason=f"manual {'enable' if enabled else 'disable'} {eid}")
    sync["edge_id"] = eid
    sync["enabled"] = enabled
    return sync


def _cf_ensure_zone(client: httpx.Client, tok: str, st: dict[str, Any]) -> tuple[str, str]:
    """Return (zone_id, account_id), resolving/caching as needed."""
    zone_id = str(st.get("zone_id") or "")
    account_id = str(st.get("account_id") or "")
    if zone_id and account_id:
        return zone_id, account_id
    host = domain()
    zone_name = ".".join(host.split(".")[-2:]) if host.count(".") >= 1 else host
    zr = client.get(
        "https://api.cloudflare.com/client/v4/zones",
        headers=_cf_headers(tok),
        params={"name": zone_name},
    )
    zj = zr.json()
    zones = (zj.get("result") or []) if zj.get("success") else []
    if not zones:
        raise RuntimeError(f"زون {zone_name} پیدا نشد — توکن Zone DNS Edit لازم است")
    zone = zones[0]
    zone_id = str(zone["id"])
    account_id = str((zone.get("account") or {}).get("id") or "")
    st["zone_id"] = zone_id
    st["account_id"] = account_id
    return zone_id, account_id


def _cf_list_a_records(
    client: httpx.Client, tok: str, zone_id: str, name: str
) -> list[dict[str, Any]]:
    r = client.get(
        f"https://api.cloudflare.com/client/v4/zones/{zone_id}/dns_records",
        headers=_cf_headers(tok),
        params={"type": "A", "name": name, "per_page": 100},
    )
    j = r.json()
    if not j.get("success"):
        raise RuntimeError(_cf_err(j) or "خواندن DNS ناموفق")
    return list(j.get("result") or [])


def sync_origin_dns(
    *,
    reason: str = "sync",
    health_by_id: dict[str, bool] | None = None,
) -> dict[str, Any]:
    """Sync Cloudflare A records for sub domain to healthy+enabled edges.

    No Load Balancing product required — only Zone DNS Edit on the API token.
    """
    tok = _cf_token()
    if not tok:
        return {
            "ok": False,
            "message": "اول توکن Cloudflare را ذخیره کن (فقط Zone DNS: Edit کافی است)",
            "cloudflare": cf_state_public(),
        }

    host = domain()
    edges = edges_public()
    st = _cf_state_raw()
    disabled = {str(x) for x in (st.get("disabled_edge_ids") or []) if x}
    auto = bool(st.get("dns_failover_auto", True))

    # Probe health if not provided
    if health_by_id is None:
        health_by_id = {}
        for e in edges:
            ip = str(e.get("ip") or "")
            eid = str(e.get("id") or "")
            if not ip:
                health_by_id[eid] = False
                continue
            https = _https_health(ip, host, timeout=7.0)
            health_by_id[eid] = bool(https.get("ok"))

    candidates: list[dict[str, Any]] = []
    for e in edges:
        eid = str(e["id"])
        if eid in disabled:
            continue
        if auto and not health_by_id.get(eid, False):
            continue
        candidates.append(e)

    # Safety: never wipe all origins
    if not candidates:
        # Prefer any enabled edge even if unhealthy; else keep DNS untouched
        enabled_edges = [e for e in edges if str(e["id"]) not in disabled]
        if enabled_edges:
            candidates = enabled_edges
            notes_safety = "همه ناسالم بودند — حداقل لبه‌های فعال در DNS نگه داشته شد"
        else:
            st["dns_failover_message"] = "هیچ لبه‌ای برای DNS نماند"
            st["last_error"] = st["dns_failover_message"]
            _cf_save(st)
            return {
                "ok": False,
                "message": st["dns_failover_message"],
                "cloudflare": cf_state_public(),
            }
    else:
        notes_safety = ""

    desired_ips = sorted({str(e["ip"]) for e in candidates if e.get("ip")})

    try:
        with httpx.Client(timeout=45.0) as client:
            # verify token lightly
            vr = client.get(
                "https://api.cloudflare.com/client/v4/user/tokens/verify",
                headers=_cf_headers(tok),
            )
            if not vr.json().get("success"):
                return {
                    "ok": False,
                    "message": "توکن Cloudflare نامعتبر است",
                    "cloudflare": cf_state_public(),
                }

            zone_id, _account_id = _cf_ensure_zone(client, tok, st)
            records = _cf_list_a_records(client, tok, zone_id, host)
            # Preserve proxied flag from existing records (default True)
            proxied = True
            if records:
                proxied = any(bool(r.get("proxied")) for r in records)
            st["proxied"] = proxied

            current_by_ip: dict[str, list[dict[str, Any]]] = {}
            for rec in records:
                content = str(rec.get("content") or "").strip()
                if not content:
                    continue
                current_by_ip.setdefault(content, []).append(rec)

            current_ips = set(current_by_ip.keys())
            desired_set = set(desired_ips)
            to_add = sorted(desired_set - current_ips)
            to_del = sorted(current_ips - desired_set)

            actions: list[str] = []
            for ip in to_del:
                for rec in current_by_ip.get(ip) or []:
                    rid = rec.get("id")
                    if not rid:
                        continue
                    dr = client.delete(
                        f"https://api.cloudflare.com/client/v4/zones/{zone_id}/dns_records/{rid}",
                        headers=_cf_headers(tok),
                    )
                    dj = dr.json()
                    if not dj.get("success"):
                        raise RuntimeError(
                            f"حذف A {ip} ناموفق: {_cf_err(dj) or dr.text[:160]}"
                        )
                    actions.append(f"-{ip}")

            for ip in to_add:
                cr = client.post(
                    f"https://api.cloudflare.com/client/v4/zones/{zone_id}/dns_records",
                    headers=_cf_headers(tok),
                    json={
                        "type": "A",
                        "name": host,
                        "content": ip,
                        "ttl": 120,
                        "proxied": proxied,
                        "comment": "astra-sub-cluster",
                    },
                )
                cj = cr.json()
                if not cj.get("success"):
                    raise RuntimeError(
                        f"افزودن A {ip} ناموفق: {_cf_err(cj) or cr.text[:160]}"
                    )
                actions.append(f"+{ip}")

            # Refresh list
            records2 = _cf_list_a_records(client, tok, zone_id, host)
            final_ips = sorted(
                {str(r.get("content") or "") for r in records2 if r.get("content")}
            )

        st["api_token"] = tok
        st["dns_origin_ips"] = final_ips
        st["dns_failover_at"] = int(time.time())
        st["dns_failover_message"] = (
            f"DNS همگام شد ({reason}): {', '.join(final_ips)}"
            + (f" | {notes_safety}" if notes_safety else "")
            + (f" | actions={','.join(actions)}" if actions else " | بدون تغییر")
        )
        st["last_ok"] = True
        st["last_error"] = ""
        st["last_sync_at"] = int(time.time())
        _cf_save(st)
        return {
            "ok": True,
            "message": st["dns_failover_message"],
            "desired_ips": desired_ips,
            "dns_origin_ips": final_ips,
            "removed": to_del,
            "added": to_add,
            "disabled_edge_ids": sorted(disabled),
            "auto": auto,
            "cloudflare": cf_state_public(),
        }
    except Exception as exc:  # noqa: BLE001
        logger.exception("sync_origin_dns")
        st["last_ok"] = False
        st["last_error"] = str(exc)[:240]
        st["dns_failover_message"] = st["last_error"]
        _cf_save(st)
        return {
            "ok": False,
            "message": f"همگام‌سازی DNS ناموفق: {exc}",
            "cloudflare": cf_state_public(),
        }


def dns_failover_tick() -> dict[str, Any]:
    """Background-friendly: if auto on + token set, probe and sync DNS."""
    st = _cf_state_raw()
    if not bool(st.get("dns_failover_auto", True)):
        return {"ok": True, "skipped": True, "reason": "auto_off"}
    if not _cf_token():
        return {"ok": True, "skipped": True, "reason": "no_token"}
    # Avoid hammering CF: min 45s between autosyncs
    last = int(st.get("dns_failover_at") or 0)
    if last and (time.time() - last) < 45:
        return {"ok": True, "skipped": True, "reason": "cooldown"}
    return sync_origin_dns(reason="auto")
