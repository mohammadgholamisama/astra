"""Best-effort Iranian ISP / mobile operator detection from client IP.

Not ASN-perfect (no MaxMind) — covers major published Irancell / MCI / Rightel /
Shatel / TCI (مخابرات) prefixes so sub-fetch analytics can label «اینترنت».
"""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path

OPERATOR_LABELS = {
    "irancell": "ایرانسل",
    "mci": "همراه اول",
    "rightel": "رایتل",
    "shatel": "شاتل",
    "tci": "مخابرات",
    "other": "سایر / نامشخص",
}

# Compact public-ish mobile / ISP prefixes (IPv4). Updated opportunistically.
_IRANCELL_CIDRS = [
    "2.144.0.0/14",
    "5.112.0.0/12",
    "5.120.0.0/13",
    "5.232.0.0/13",
    "31.14.144.0/20",
    "37.129.0.0/16",
    "37.254.0.0/15",
    "46.100.0.0/16",
    "78.38.0.0/15",
    "80.191.0.0/16",
    "85.185.0.0/16",
    "91.98.0.0/15",
    "92.42.48.0/21",
    "94.182.0.0/15",
    "151.232.0.0/14",
    "151.238.0.0/15",
    "151.240.0.0/13",
    "176.65.192.0/19",
    "178.131.0.0/16",
    "185.55.224.0/22",
    "188.158.0.0/15",
    "188.212.224.0/19",
    "217.219.0.0/16",
]

_MCI_CIDRS = [
    "5.22.0.0/17",
    "5.52.0.0/16",
    "5.106.0.0/17",
    "5.201.128.0/17",
    "5.208.0.0/17",
    "5.232.0.0/14",
    "31.2.128.0/17",
    "31.56.0.0/14",
    "37.254.0.0/16",
    "46.209.0.0/16",
    "78.39.0.0/16",
    "79.127.0.0/17",
    "80.66.176.0/20",
    "85.9.64.0/18",
    "89.165.0.0/17",
    "91.99.0.0/16",
    "91.251.0.0/16",
    "109.110.160.0/19",
    "178.252.128.0/17",
    "188.136.128.0/17",
    "217.218.0.0/15",
]

_RIGHTEL_CIDRS = [
    "5.62.192.0/19",
    "5.73.0.0/16",
    "5.74.0.0/16",
    "5.134.160.0/22",
    "5.200.96.0/19",
    "5.201.0.0/17",
    "31.130.176.0/20",
    "37.137.0.0/19",
    "37.254.192.0/18",
    "46.224.0.0/16",
    "89.198.0.0/16",
    "91.225.52.0/22",
    "94.101.128.0/17",
    "164.138.128.0/17",
    "185.45.80.0/22",
    "185.141.212.0/22",
    "185.161.112.0/22",
    "188.208.32.0/19",
]

# Aria Shatel (AS31549) — home/ADSL/fiber common on Update
_SHATEL_CIDRS = [
    "37.202.224.0/20",
    "84.241.0.0/18",
    "85.15.0.0/18",
    "94.182.0.0/16",
    "94.183.0.0/17",
    "151.232.0.0/14",
    "151.238.0.0/15",
    "151.239.0.0/16",
]

# TCI / مخابرات ایران (AS58224) — provincial fixed-line
_TCI_CIDRS = [
    "2.176.0.0/12",
    "2.188.0.0/14",
    "5.53.32.0/19",
    "5.62.160.0/19",
    "5.74.0.0/16",
    "5.75.0.0/17",
    "5.104.208.0/21",
    "5.190.0.0/16",
]


def _nets(cidrs: list[str]) -> list[ipaddress.IPv4Network]:
    out: list[ipaddress.IPv4Network] = []
    for c in cidrs:
        try:
            out.append(ipaddress.IPv4Network(c, strict=False))
        except ValueError:
            continue
    # Longest prefix first
    out.sort(key=lambda n: n.prefixlen, reverse=True)
    return out


# More-specific / ISP-first so Shatel wins over broad Irancell overlaps where needed.
_NETS: list[tuple[str, list[ipaddress.IPv4Network]]] = [
    ("rightel", _nets(_RIGHTEL_CIDRS)),
    ("shatel", _nets(_SHATEL_CIDRS)),
    ("irancell", _nets(_IRANCELL_CIDRS)),
    ("mci", _nets(_MCI_CIDRS)),
    ("tci", _nets(_TCI_CIDRS)),
]


def _tci_routes():
    path = Path(__file__).resolve().parents[3] / "deploy" / "tci-as58224.cidrs"
    if not path.is_file():
        return ()
    return tuple(
        ipaddress.ip_network(line) for line in path.read_text().splitlines()
        if line and not line.startswith("#")
    )


_TCI_ORIGIN = _tci_routes()


def is_tci_origin(ip: str | None) -> bool:
    try:
        addr = ipaddress.ip_address(ip or "")
    except ValueError:
        return False
    return any(addr in prefix for prefix in _TCI_ORIGIN)



def classify_operator(ip: str | None) -> str:
    """Return irancell|mci|rightel|shatel|tci|other."""
    raw = (ip or "").strip().split(",")[0].strip()
    if not raw or raw in ("unknown", "127.0.0.1", "::1"):
        return "other"
    if is_tci_origin(raw):
        return "tci"
    # Other operators use the built-in IPv4 ranges.
    if ":" in raw:
        return "other"
    if not re.match(r"^\d{1,3}(\.\d{1,3}){3}$", raw):
        return "other"
    try:
        addr = ipaddress.IPv4Address(raw)
    except ValueError:
        return "other"
    for code, nets in _NETS:
        for net in nets:
            if addr in net:
                return code
    return "other"


def operator_label(code: str) -> str:
    return OPERATOR_LABELS.get(code, OPERATOR_LABELS["other"])


def is_known_operator(code: str | None) -> bool:
    c = (code or "").strip().lower()
    return c in OPERATOR_LABELS and c != "other"


_GENERIC_ISP_LABELS = {
    "",
    "isp",
    "other",
    "unknown",
    "n/a",
    "na",
    "نامشخص",
    "سایر",
    "سایر / نامشخص",
    "اینترنت",
    "شبکه",
}


def looks_like_generic_isp_label(label: str | None) -> bool:
    """True when stored label is a useless placeholder (not a real ISP/op name)."""
    raw = (label or "").strip()
    if not raw:
        return True
    low = raw.lower()
    if low in _GENERIC_ISP_LABELS:
        return True
    if raw in _GENERIC_ISP_LABELS:
        return True
    return False
