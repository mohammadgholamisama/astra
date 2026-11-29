"""Public subscription info page — clean end-user UI (no panel/coeff internals)."""

from __future__ import annotations

import base64
import html
import io
import math
import re
from typing import Any

import qrcode

from app.services.jalali import (
    format_jalali_from_dt,
    format_jalali_from_unix,
    to_fa_digits,
)


def _expire_remaining_label(expire: int | None, *, status: str = "") -> str:
    """Human remaining / overdue text for the public sub page."""
    import time

    s = (status or "").lower()
    if s == "on_hold":
        return "از اولین اتصال شروع می‌شود"
    if not expire or int(expire) <= 0:
        return "بدون محدودیت زمانی"
    left = int(expire) - int(time.time())
    if left <= 0 or s == "expired":
        overdue = abs(left)
        if overdue < 3600:
            return "منقضی شده"
        days = overdue // 86400
        if days <= 0:
            hours = max(1, overdue // 3600)
            return f"منقضی شده · {to_fa_digits(hours)} ساعت پیش"
        return f"منقضی شده · {to_fa_digits(days)} روز پیش"
    days = left // 86400
    hours = (left % 86400) // 3600
    if days >= 1:
        if hours > 0:
            return f"{to_fa_digits(days)} روز و {to_fa_digits(hours)} ساعت مانده"
        return f"{to_fa_digits(days)} روز مانده"
    if hours >= 1:
        mins = (left % 3600) // 60
        if mins > 0:
            return f"{to_fa_digits(hours)} ساعت و {to_fa_digits(mins)} دقیقه مانده"
        return f"{to_fa_digits(hours)} ساعت مانده"
    mins = max(1, left // 60)
    return f"{to_fa_digits(mins)} دقیقه مانده"


def _format_bytes(n: int) -> str:
    n = int(n or 0)
    if n <= 0:
        return "۰"
    units = ["بایت", "کیلوبایت", "مگابایت", "گیگابایت", "ترابایت"]
    x = float(n)
    i = 0
    while x >= 1024 and i < len(units) - 1:
        x /= 1024
        i += 1
    if x >= 100:
        num = f"{x:.0f}"
    elif x >= 10:
        num = f"{x:.1f}"
    else:
        num = f"{x:.2f}"
    return f"{to_fa_digits(num)} {units[i]}"


def _proto(link: str) -> str:
    m = re.match(r"^([a-z0-9]+)://", (link or "").lower())
    if not m:
        return "config"
    p = m.group(1)
    aliases = {"ss": "shadowsocks", "ssr": "shadowsocks", "hy2": "hysteria2", "hysteria": "hysteria"}
    return aliases.get(p, p)


def _status_meta(status: str) -> tuple[str, str]:
    s = (status or "").lower()
    if s == "active":
        return "فعال", "ok"
    if s == "on_hold":
        return "از اولین استفاده", "warn"
    if s == "limited":
        return "اتمام حجم", "danger"
    if s == "expired":
        return "منقضی", "danger"
    if s == "disabled":
        return "غیرفعال", "muted"
    return status or "—", "muted"


def _qr_data_url(text: str) -> str:
    # Compact QR — smaller base64 payload for weak mobile networks
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=4,
        border=1,
    )
    qr.add_data(text)
    qr.make(fit=True)
    img = qr.make_image(fill_color="#0f172a", back_color="#ffffff")
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def _donut_svg(pct: float | None, tone: str) -> str:
    size = 132
    stroke = 10
    r = (size - stroke) / 2
    c = 2 * math.pi * r
    if pct is None:
        dash = f"0 {c}"
        show = "∞"
        sub = "نامحدود"
    else:
        p = max(0.0, min(100.0, float(pct)))
        filled = c * (p / 100.0)
        dash = f"{filled:.2f} {c:.2f}"
        show = to_fa_digits(f"{p:.0f}" if p >= 10 else f"{p:.1f}")
        sub = "مصرف‌شده"
    colors = {
        "ok": "#0d9488",
        "warn": "#d97706",
        "danger": "#e11d48",
        "muted": "#64748b",
    }
    col = colors.get(tone, colors["muted"])
    return f"""<svg class="donut" viewBox="0 0 {size} {size}" width="{size}" height="{size}" aria-hidden="true">
  <circle cx="{size/2}" cy="{size/2}" r="{r}" fill="none" stroke="currentColor" stroke-width="{stroke}" class="donut-track"/>
  <circle cx="{size/2}" cy="{size/2}" r="{r}" fill="none" stroke="{col}" stroke-width="{stroke}"
    stroke-linecap="round" stroke-dasharray="{dash}" transform="rotate(-90 {size/2} {size/2})"/>
  <text x="50%" y="47%" text-anchor="middle" class="donut-num">{show}{"٪" if pct is not None else ""}</text>
  <text x="50%" y="60%" text-anchor="middle" class="donut-sub">{sub}</text>
</svg>"""


_LINK_META: dict[str, tuple[str, str]] = {
    "channel": (
        "کانال",
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 11v2a1 1 0 0 0 1 1h1.4l1.7 4.2A1.5 1.5 0 0 0 8.5 20h.7a1 1 0 0 0 1-.8L11 14h1"/><path d="M5 8.5 20.2 4.2a1 1 0 0 1 1.3.9v9.8a1 1 0 0 1-1.3.9L5 11.5"/><path d="M5 8.5v3"/></svg>',
    ),
    "support": (
        "پشتیبان",
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 13v-1a8 8 0 0 1 16 0v1"/><rect x="2" y="12" width="4" height="7" rx="2"/><rect x="18" y="12" width="4" height="7" rx="2"/><path d="M20 19a4 4 0 0 1-4 4h-2"/><circle cx="12" cy="19" r="1" fill="currentColor" stroke="none"/></svg>',
    ),
    "app": (
        "برنامه",
        '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="7" y="2.5" width="10" height="19" rx="2.2"/><path d="M12 8.2v6.2"/><path d="m9.6 11.8 2.4 2.4 2.4-2.4"/><path d="M11 18.8h2"/></svg>',
    ),
}


def render_subscription_page(
    *,
    panel_name: str,
    username: str,
    status: str,
    used: int,
    limit: int,
    expire: int | None,
    sub_url: str,
    configs: list[dict[str, Any]],
    panels_usage: list[dict[str, Any]] | None = None,
    device_limit: int = 0,
    public_links: dict[str, str] | None = None,
    rank_operator: str | None = None,
    created_at=None,
) -> str:
    del panels_usage  # end-users must not see panel/coeff breakdown
    _ = rank_operator
    used_i = int(used or 0)
    limit_i = int(limit or 0)
    unlimited = limit_i <= 0
    remain = None if unlimited else max(0, limit_i - used_i)
    if unlimited:
        pct = None
        bar_tone = "muted"
    else:
        pct = min(100.0, round(used_i / limit_i * 1000) / 10) if limit_i else 0.0
        bar_tone = "ok" if pct < 70 else "warn" if pct < 90 else "danger"

    status_label, status_tone = _status_meta(status)
    created_label = format_jalali_from_dt(
        created_at, with_time=True, with_weekday=True
    )
    if (status or "").lower() == "on_hold":
        expire_date_label = "از اولین استفاده"
    else:
        expire_date_label = format_jalali_from_unix(expire)
    expire_remain_label = _expire_remaining_label(expire, status=status)
    expire_label = (
        expire_date_label
        if (status or "").lower() == "on_hold" or not expire or int(expire) <= 0
        else f"{expire_date_label} · {expire_remain_label}"
    )
    used_label = _format_bytes(used_i)
    limit_label = "نامحدود" if unlimited else _format_bytes(limit_i)
    remain_label = "نامحدود" if remain is None else _format_bytes(remain)
    count_label = to_fa_digits(len(configs))
    device_limit_i = int(device_limit or 0)

    brand = html.escape(panel_name or "Astra")
    user_esc = html.escape(username)
    sub_esc = html.escape(sub_url)
    # Do NOT embed share URIs in HTML/JS: Cloudflare Email Obfuscation rewrites
    # ``uuid@host`` and large inline payloads get truncated on the edge tunnel.
    # Copy buttons lazy-fetch ``?raw=1`` (Base64 feed) instead.
    qr_url = _qr_data_url(sub_url)
    donut = _donut_svg(pct, bar_tone)

    device_chip = ""
    if device_limit_i > 0:
        device_chip = (
            f'<span class="badge soft">'
            f'محدودیت: {to_fa_digits(device_limit_i)} کاربر'
            f"</span>"
        )

    plinks = public_links or {}
    quick_cards: list[str] = []
    for key, (label, icon_svg) in _LINK_META.items():
        raw = str(plinks.get(key) or "").strip()
        if not raw:
            continue
        href = html.escape(raw, quote=True)
        label_esc = html.escape(label)
        quick_cards.append(
            f'<a class="qlink qlink-{html.escape(key)}" href="{href}" '
            f'target="_blank" rel="noopener noreferrer" title="{label_esc}">'
            f'<span class="qlink-ico">{icon_svg}</span>'
            f'<span class="qlink-label">{label_esc}</span>'
            f"</a>"
        )
    quick_html = ""
    if quick_cards:
        n = len(quick_cards)
        quick_joined = "\n    ".join(quick_cards)
        quick_html = f"""<section class="card links-card" aria-label="دسترسی سریع">
  <div class="links-head">
    <h2>دسترسی سریع</h2>
  </div>
  <div class="qlink-grid qlink-n{n}">
    {quick_joined}
  </div>
</section>"""

    cfg_rows = []
    real_n = 0
    for i, c in enumerate(configs):
        link = c["link"]
        kind = str(c.get("kind") or "").strip().lower()
        # status / promo / group notices — display-only, no # numbering
        is_special = kind in ("notice", "status", "promo")
        if kind == "status":
            proto_label = "وضعیت"
        elif kind == "promo":
            proto_label = "شعار"
        elif kind == "notice":
            proto_label = "اطلاع"
        else:
            proto_label = _proto(link)
        proto = html.escape(proto_label)
        remark = html.escape(str(c.get("remark") or "").strip())
        # Never put raw share URIs in HTML text — CF Email Obfuscation turns
        # ``uuid@host`` into ``[email protected]`` and breaks the page.
        if remark:
            preview = remark
        elif is_special:
            preview = html.escape(proto_label)
        else:
            preview = html.escape(_proto(link))
        if is_special:
            idx_html = ""
            title_html = ""
        else:
            real_n += 1
            idx_html = f'<span class="idx">#{to_fa_digits(real_n)}</span>'
            title_html = f'<span class="cfg-name">{remark}</span>' if remark else ""
        special_cls = " special" if is_special else ""
        if kind == "notice":
            special_cls += " notice"
        elif kind == "status":
            special_cls += " status"
        elif kind == "promo":
            special_cls += " promo"
        created_html = ""
        if not is_special:
            created_raw = c.get("created_at")
            created_label = ""
            if created_raw:
                try:
                    from datetime import datetime, timezone

                    if isinstance(created_raw, (int, float)):
                        dt = datetime.fromtimestamp(float(created_raw), tz=timezone.utc)
                    else:
                        s = str(created_raw).strip()
                        if s.endswith("Z"):
                            s = s[:-1] + "+00:00"
                        dt = datetime.fromisoformat(s)
                        if dt.tzinfo is None:
                            dt = dt.replace(tzinfo=timezone.utc)
                    # Display in Iran time for the public sub page
                    try:
                        from zoneinfo import ZoneInfo

                        dt_local = dt.astimezone(ZoneInfo("Asia/Tehran"))
                    except Exception:  # noqa: BLE001
                        dt_local = dt
                    created_label = dt_local.strftime("%Y/%m/%d %H:%M")
                    created_label = to_fa_digits(created_label)
                except Exception:  # noqa: BLE001
                    created_label = ""
            if created_label:
                created_html = (
                    f'<span class="cfg-created" dir="rtl">'
                    f"ساخته‌شده: {html.escape(created_label)}</span>"
                )
        cfg_rows.append(
            f"""<article class="cfg{special_cls}" data-i="{i}" dir="ltr">
  <div class="cfg-meta">
    <span class="proto{" notice" if is_special else ""}">{proto}</span>
    {idx_html}
    {title_html}
    {created_html}
  </div>
  <code class="cfg-link{" notice-text" if is_special else ""}" dir="ltr" title="{html.escape(remark or link)}">{preview}</code>
  <button type="button" class="btn ghost sm" data-copy-one="{i}">کپی</button>
</article>"""
        )
    configs_html = (
        "\n".join(cfg_rows) if cfg_rows else '<p class="empty-cfg">هنوز کانفیگی آماده نیست.</p>'
    )

    banner = ""
    if status_tone == "danger" or (status or "").lower() == "disabled":
        s = (status or "").lower()
        if s == "limited":
            msg = "حجم شما تمام شده و سرویس موقتاً قطع است."
        elif s == "expired":
            msg = "اشتراک منقضی شده و سرویس قطع است."
        else:
            msg = "این اشتراک غیرفعال است."
        tone = "danger" if status_tone == "danger" else "muted"
        banner = f'<div class="banner {tone}" role="alert">{html.escape(msg)}</div>'

    return f"""<!DOCTYPE html>
<html lang="fa" dir="rtl" data-theme="dark">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"/>
<meta name="color-scheme" content="dark light"/>
<meta name="theme-color" content="#0b1220"/>
<title>{brand} · {user_esc}</title>
<meta name="format-detection" content="email=no, telephone=no"/>
<meta name="robots" content="noindex,nofollow"/>
<link rel="preconnect" href="https://fonts.googleapis.com"/>
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin/>
<link href="https://fonts.googleapis.com/css2?family=Fredoka:wght@600;700&family=Vazirmatn:wght@400;500;600;700;800&display=swap" rel="stylesheet"/>
<style>
:root,[data-theme="dark"]{{
  --bg:#0b1220;--card:#121a2b;--line:#243149;--text:#e8eef7;--muted:#8b9bb4;
  --accent:#14b8a6;--danger:#f43f5e;--warn:#f59e0b;--ok:#10b981;--input:#0a101c;
  --shadow:0 1px 0 rgba(255,255,255,.04) inset,0 8px 24px rgba(0,0,0,.28);
  --font:"Vazirmatn",Tahoma,"Segoe UI",system-ui,sans-serif;
  --brand:"Fredoka","Vazirmatn",cursive,sans-serif;
  color-scheme:dark;
}}
[data-theme="light"]{{
  --bg:#f3f5f8;--card:#fff;--line:#e2e8f0;--text:#0f172a;--muted:#64748b;
  --accent:#0f766e;--danger:#e11d48;--warn:#d97706;--ok:#059669;--input:#f8fafc;
  --shadow:0 1px 2px rgba(15,23,42,.06),0 8px 20px rgba(15,23,42,.04);
  color-scheme:light;
}}
*{{box-sizing:border-box}}
html{{-webkit-text-size-adjust:100%}}
body{{
  margin:0;color:var(--text);background:var(--bg);
  font:400 15px/1.65 var(--font);
}}
.wrap{{
  max-width:640px;margin:0 auto;
  padding:max(16px,env(safe-area-inset-top)) max(14px,env(safe-area-inset-right))
    max(56px,env(safe-area-inset-bottom)) max(14px,env(safe-area-inset-left));
}}
.hero{{
  background:var(--card);border:1px solid var(--line);border-radius:16px;
  padding:18px 16px;margin-bottom:12px;box-shadow:var(--shadow);
  border-top:3px solid var(--accent);
}}
.hero-bar{{display:flex;align-items:flex-start;justify-content:space-between;gap:12px}}
.hero-id{{min-width:0;flex:1}}
.brand{{
  margin:0;font-size:clamp(1.35rem,5.5vw,1.75rem);font-weight:700;
  letter-spacing:-.02em;color:var(--text);font-family:var(--brand);
}}
.user-pill{{
  display:inline-block;margin-top:8px;padding:5px 10px;border-radius:8px;
  background:var(--input);border:1px solid var(--line);font-size:.82rem;color:var(--muted);
  max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
}}
.user-pill b{{color:var(--text);font-weight:700}}
.theme-btn{{
  flex-shrink:0;width:40px;height:40px;border-radius:10px;border:1px solid var(--line);
  background:var(--input);color:var(--muted);cursor:pointer;display:grid;place-items:center;padding:0;
}}
.theme-btn svg{{width:18px;height:18px;display:block}}
.theme-btn .ico-sun{{display:none}}
[data-theme="light"] .theme-btn .ico-moon{{display:none}}
[data-theme="light"] .theme-btn .ico-sun{{display:block}}
.chips{{display:flex;flex-wrap:wrap;gap:6px;margin-top:14px}}
.badge{{
  display:inline-flex;align-items:center;gap:5px;padding:5px 10px;border-radius:999px;
  border:1px solid var(--line);font-size:.75rem;font-weight:600;background:var(--input);white-space:nowrap;
}}
.badge.ok{{color:var(--ok);border-color:var(--ok);background:transparent}}
.badge.warn{{color:var(--warn);border-color:var(--warn);background:transparent}}
.badge.danger{{color:var(--danger);border-color:var(--danger);background:transparent}}
.badge.muted,.badge.soft{{color:var(--muted)}}
.banner{{
  padding:12px 14px;border-radius:12px;margin-bottom:12px;font-size:.88rem;line-height:1.6;
  border:1px solid var(--danger);background:var(--card);color:var(--danger);
}}
.banner.muted{{border-color:var(--line);color:var(--muted)}}
.usage-card,.card{{
  background:var(--card);border:1px solid var(--line);border-radius:16px;
  padding:16px;margin-bottom:12px;box-shadow:var(--shadow);
}}
.usage-card{{display:grid;grid-template-columns:auto 1fr;gap:16px;align-items:center}}
.donut{{color:var(--line);display:block;width:min(132px,36vw);height:auto}}
.donut-num{{fill:var(--text);font-weight:700;font-size:22px}}
.donut-sub{{fill:var(--muted);font-size:10px}}
.usage-side{{min-width:0}}
.remain-label{{margin:0 0 2px;color:var(--muted);font-size:.78rem}}
.remain-value{{margin:0 0 12px;font-size:clamp(1.35rem,4.8vw,1.85rem);font-weight:700;letter-spacing:-.02em;line-height:1.2}}
.stats-mini{{display:grid;grid-template-columns:1fr 1fr;gap:8px}}
.stat-mini{{padding:10px;border-radius:10px;border:1px solid var(--line);background:var(--input);min-width:0}}
.stat-mini.wide{{grid-column:1 / -1}}
.stat-mini span{{display:block;color:var(--muted);font-size:.7rem}}
.stat-mini b{{display:block;margin-top:3px;font-size:.86rem;font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:normal;line-height:1.35}}
.card h2{{margin:0 0 4px;font-size:1rem;font-weight:700}}
.card .hint{{margin:0 0 12px;color:var(--muted);font-size:.8rem;line-height:1.5}}
.links-card{{padding:12px 14px}}
.links-head h2{{margin:0 0 10px;font-size:.8rem;color:var(--muted);font-weight:600}}
.qlink-grid{{display:grid;gap:8px;grid-template-columns:repeat(3,minmax(0,1fr))}}
.qlink-grid.qlink-n1{{grid-template-columns:1fr}}
.qlink-grid.qlink-n2{{grid-template-columns:repeat(2,minmax(0,1fr))}}
.qlink{{
  display:flex;flex-direction:column;align-items:center;gap:6px;padding:12px 8px;
  border-radius:12px;border:1px solid var(--line);background:var(--input);
  text-decoration:none;color:inherit;text-align:center;-webkit-tap-highlight-color:transparent;
}}
.qlink-ico{{
  width:34px;height:34px;border-radius:10px;display:grid;place-items:center;
  color:var(--accent);background:var(--card);border:1px solid var(--line);
}}
.qlink-channel .qlink-ico{{color:#0ea5e9}}
.qlink-support .qlink-ico{{color:#8b5cf6}}
.qlink-app .qlink-ico{{color:#10b981}}
.qlink-ico svg{{width:16px;height:16px;display:block}}
.qlink-label{{font-weight:700;font-size:.75rem;max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}}
.sub-grid{{display:grid;grid-template-columns:auto 1fr;gap:14px;align-items:center}}
.qr-frame{{padding:8px;border-radius:12px;background:#fff;border:1px solid var(--line);line-height:0}}
.qr-frame img{{display:block;width:120px;height:120px;border-radius:4px}}
.sub-side{{min-width:0;width:100%}}
input#sub{{
  width:100%;padding:10px 12px;border-radius:10px;border:1px solid var(--line);
  background:var(--input);color:var(--text);font:12px/1.4 ui-monospace,Menlo,Consolas,monospace;
  direction:ltr;text-align:left;margin-bottom:8px;
}}
.sub-actions{{display:flex;gap:8px}}
.btn{{
  appearance:none;border:0;cursor:pointer;border-radius:10px;padding:10px 14px;
  font:inherit;font-weight:700;display:inline-flex;align-items:center;justify-content:center;
  background:var(--accent);color:#fff;text-decoration:none;
}}
.btn:disabled{{opacity:.45;cursor:not-allowed}}
.btn.ghost{{background:transparent;color:var(--text);border:1px solid var(--line)}}
.btn.sm{{padding:7px 10px;font-size:.78rem;font-weight:600}}
.cfg-head{{display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;margin-bottom:10px}}
.cfg-head h2{{margin:0}}
.cfg-list{{display:flex;flex-direction:column;gap:6px}}
.cfg{{
  display:grid;grid-template-columns:1fr auto;gap:6px 8px;align-items:center;
  padding:10px;border-radius:10px;border:1px solid var(--line);background:var(--input);
  direction:ltr;text-align:left;unicode-bidi:isolate;
}}
.cfg.notice,.cfg.status,.cfg.promo{{border-color:var(--warn)}}
.cfg-meta{{
  grid-column:1/-1;display:flex;flex-wrap:wrap;gap:6px;align-items:center;
  justify-content:flex-start;direction:ltr;text-align:left;
}}
.proto{{
  font-size:.68rem;font-weight:700;text-transform:uppercase;letter-spacing:.03em;
  padding:2px 7px;border-radius:999px;border:1px solid var(--line);color:var(--accent);
}}
.proto.notice{{color:var(--warn);text-transform:none}}
.cfg-name{{
  font-size:.8rem;font-weight:700;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
  max-width:min(100%,280px);direction:ltr;text-align:left;unicode-bidi:isolate;
}}
.cfg-created{{
  margin-inline-start:auto;font-size:.72rem;color:var(--muted);white-space:nowrap
}}
.idx{{font-size:.7rem;color:var(--muted);font-variant-numeric:tabular-nums}}
.cfg-link{{
  font-size:.72rem;color:var(--muted);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;
  min-width:0;direction:ltr;text-align:left;unicode-bidi:isolate;
}}
.cfg-link.notice-text{{color:var(--text);font-weight:600;font-size:.84rem;white-space:normal;line-height:1.45}}
.cfg.more-hidden{{display:none}}
.empty-cfg{{color:var(--muted);text-align:center;padding:16px 8px;margin:0}}
#showMore{{width:100%;margin-top:8px}}
.toast{{
  position:fixed;bottom:max(14px,env(safe-area-inset-bottom));left:50%;
  transform:translateX(-50%) translateY(140%);opacity:0;
  background:var(--card);border:1px solid var(--line);color:var(--text);
  padding:9px 14px;border-radius:10px;box-shadow:var(--shadow);font-size:.86rem;font-weight:600;
  z-index:50;pointer-events:none;white-space:nowrap;
}}
.toast.show{{transform:translateX(-50%) translateY(0);opacity:1}}
.footer{{text-align:center;color:var(--muted);font-size:.72rem;margin-top:8px}}
@media (max-width:560px){{
  .usage-card{{grid-template-columns:1fr;justify-items:center;text-align:center}}
  .stats-mini{{text-align:right}}
  .sub-grid{{grid-template-columns:1fr;justify-items:center;text-align:center}}
  .sub-actions,.cfg-head .btn{{width:100%}}
  .sub-actions .btn{{width:100%}}
}}
@media (max-width:360px){{
  .qlink-grid,.qlink-grid.qlink-n2{{grid-template-columns:1fr}}
  .qlink{{flex-direction:row;justify-content:flex-start;text-align:right;padding:10px 12px;gap:10px}}
}}
</style>
</head>
<body>
<!--email_off-->
<div class="wrap">
  <header class="hero">
    <div class="hero-bar">
      <div class="hero-id">
        <h1 class="brand">{brand}</h1>
        <div class="user-pill">اشتراک · <b dir="ltr">{user_esc}</b></div>
      </div>
      <button type="button" class="theme-btn" id="themeBtn" aria-label="تغییر تم" title="تغییر تم">
        <svg class="ico-moon" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M21 14.3A8.5 8.5 0 0 1 9.7 3 7 7 0 1 0 21 14.3z"/></svg>
        <svg class="ico-sun" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>
      </button>
    </div>
    <div class="chips">
      <span class="badge {status_tone}">{html.escape(status_label)}</span>
      <span class="badge soft" title="تاریخ ساخت اشتراک">{html.escape(created_label)}</span>
      <span class="badge soft" title="تاریخ انقضای اشتراک">{html.escape(expire_label)}</span>
      <span class="badge soft">{count_label} کانفیگ</span>
      {device_chip}
    </div>
  </header>

  {banner}

  <section class="usage-card" aria-label="مصرف" id="usageCard">
    <div id="donutWrap">{donut}</div>
    <div class="usage-side">
      <p class="remain-label">حجم باقی‌مانده</p>
      <p class="remain-value" id="remainVal">{remain_label}</p>
      <div class="stats-mini">
        <div class="stat-mini"><span>مصرف‌شده</span><b id="usedVal">{used_label}</b></div>
        <div class="stat-mini"><span>سقف حجم</span><b id="limitVal">{limit_label}</b></div>
        <div class="stat-mini wide"><span>تاریخ ساخت</span><b>{html.escape(created_label)}</b></div>
        <div class="stat-mini"><span>انقضای اشتراک</span><b>{html.escape(expire_date_label)}</b></div>
        <div class="stat-mini"><span>زمان باقی‌مانده</span><b>{html.escape(expire_remain_label)}</b></div>
      </div>
    </div>
  </section>

  {quick_html}

  <section class="card">
    <h2>لینک اشتراک</h2>
    <p class="hint">در v2rayNG / Hiddify / Streisand به‌عنوان Subscription وارد کنید. QR همان لینک است.</p>
    <div class="sub-grid">
      <div class="qr-frame">
        <img src="{qr_url}" width="120" height="120" alt="QR لینک ساب" loading="lazy" decoding="async"/>
      </div>
      <div class="sub-side">
        <input id="sub" readonly value="{sub_esc}" onclick="this.select()"/>
        <div class="sub-actions">
          <button type="button" class="btn" id="copySub">کپی لینک ساب</button>
        </div>
      </div>
    </div>
  </section>

  <section class="card">
    <div class="cfg-head">
      <h2>کانفیگ‌ها ({count_label})</h2>
      <button type="button" class="btn" id="copyAll" {"disabled" if not configs else ""}>کپی همه</button>
    </div>
    <p class="hint">همه را یکجا یا تک‌تک کپی کنید.</p>
    <div class="cfg-list" id="cfgList">
      {configs_html}
    </div>
  </section>

  <p class="footer">{brand}</p>
</div>
<div class="toast" id="toast" role="status"></div>
<!--email_off-->
<script>
(function(){{
  var LINKS=null;
  var root=document.documentElement,themeBtn=document.getElementById('themeBtn'),toastEl=document.getElementById('toast'),toastTimer;
  function applyTheme(t){{
    root.setAttribute('data-theme',t);
    try{{localStorage.setItem('astra-sub-theme',t);}}catch(e){{}}
    document.querySelector('meta[name="theme-color"]').setAttribute('content',t==='light'?'#f3f5f8':'#0b1220');
  }}
  var saved=null;try{{saved=localStorage.getItem('astra-sub-theme');}}catch(e){{}}
  applyTheme(saved||((window.matchMedia&&window.matchMedia('(prefers-color-scheme: light)').matches)?'light':'dark'));
  themeBtn.addEventListener('click',function(){{applyTheme(root.getAttribute('data-theme')==='dark'?'light':'dark');}});
  function toast(msg){{
    toastEl.textContent=msg;toastEl.classList.add('show');clearTimeout(toastTimer);
    toastTimer=setTimeout(function(){{toastEl.classList.remove('show');}},1400);
  }}
  function copyText(text){{
    if(navigator.clipboard&&navigator.clipboard.writeText){{
      navigator.clipboard.writeText(text).then(function(){{toast('کپی شد');}}).catch(fallback);
    }} else fallback();
    function fallback(){{
      var ta=document.createElement('textarea');ta.value=text;document.body.appendChild(ta);ta.select();
      try{{document.execCommand('copy');toast('کپی شد');}}catch(e){{toast('کپی ناموفق');}}
      ta.remove();
    }}
  }}
  function b64ToUtf8(b64){{
    var bin=atob((b64||'').replace(/\\s+/g,''));
    if(window.TextDecoder){{
      var bytes=new Uint8Array(bin.length);
      for(var i=0;i<bin.length;i++) bytes[i]=bin.charCodeAt(i);
      return new TextDecoder('utf-8').decode(bytes);
    }}
    try{{return decodeURIComponent(escape(bin));}}catch(e){{return bin;}}
  }}
  function loadLinks(){{
    if(LINKS) return Promise.resolve(LINKS);
    // /sub/{{token}} is always the Base64 feed (browser UI lives on /info).
    var feedUrl=location.pathname.replace(/\\/info\\/?$/,'')+'?raw=1';
    return fetch(feedUrl,{{
      headers:{{'Accept':'text/plain,*/*','X-Astra-Sub':'copy'}},
      credentials:'same-origin',
      cache:'no-store'
    }})
      .then(function(r){{if(!r.ok) throw new Error('feed'); return r.text();}})
      .then(function(txt){{
        var body=b64ToUtf8(txt.trim());
        LINKS=body.split(/\\r?\\n/).map(function(s){{return s.trim();}}).filter(Boolean);
        return LINKS;
      }});
  }}
  document.getElementById('copySub').addEventListener('click',function(){{copyText(document.getElementById('sub').value);}});
  document.getElementById('copyAll').addEventListener('click',function(){{
    loadLinks().then(function(links){{
      if(links.length) copyText(links.join('\\n'));
      else toast('کانفیگی نیست');
    }}).catch(function(){{toast('بارگذاری ناموفق');}});
  }});
  document.getElementById('cfgList').addEventListener('click',function(e){{
    var btn=e.target.closest('[data-copy-one]');if(!btn)return;
    var i=Number(btn.getAttribute('data-copy-one'));
    loadLinks().then(function(links){{
      if(links[i]) copyText(links[i]);
      else toast('پیدا نشد');
    }}).catch(function(){{toast('بارگذاری ناموفق');}});
  }});
  var items=document.querySelectorAll('#cfgList .cfg');
  if(items.length>8){{
    for(var i=8;i<items.length;i++) items[i].classList.add('more-hidden');
    var more=document.createElement('button');
    more.type='button';more.className='btn ghost';more.id='showMore';
    more.textContent='نمایش همه ('+items.length+')';
    document.getElementById('cfgList').appendChild(more);
    more.addEventListener('click',function(){{
      for(var j=0;j<items.length;j++) items[j].classList.remove('more-hidden');
      more.remove();
    }});
  }}
  function faDigits(s){{return String(s).replace(/[0-9]/g,function(d){{return '۰۱۲۳۴۵۶۷۸۹'[d];}});}}
  function fmtBytes(n){{
    n=Number(n)||0;if(n<=0) return '۰';
    var u=['بایت','کیلوبایت','مگابایت','گیگابایت','ترابایت'],x=n,i=0;
    while(x>=1024&&i<u.length-1){{x/=1024;i++;}}
    var num=x>=100?x.toFixed(0):x>=10?x.toFixed(1):x.toFixed(2);
    return faDigits(num)+' '+u[i];
  }}
  function paintUsage(d){{
    if(!d||d.error) return;
    var used=Number(d.used)||0,limit=Number(d.limit)||0;
    var remain=limit<=0?null:Math.max(0,limit-used);
    var usedEl=document.getElementById('usedVal');
    var remainEl=document.getElementById('remainVal');
    var limitEl=document.getElementById('limitVal');
    if(usedEl) usedEl.textContent=fmtBytes(used);
    if(remainEl) remainEl.textContent=remain==null?'نامحدود':fmtBytes(remain);
    if(limitEl) limitEl.textContent=limit<=0?'نامحدود':fmtBytes(limit);
    var wrap=document.getElementById('donutWrap');
    if(!wrap) return;
    var pct=limit<=0?null:Math.min(100,Math.round(used/limit*1000)/10);
    var tone=pct==null?'muted':pct<70?'ok':pct<90?'warn':'danger';
    var colors={{ok:'#0d9488',warn:'#d97706',danger:'#e11d48',muted:'#64748b'}};
    var size=132,stroke=10,r=(size-stroke)/2,c=2*Math.PI*r;
    var dash,show,sub;
    if(pct==null){{dash='0 '+c;show='∞';sub='نامحدود';}}
    else{{
      var filled=c*(pct/100);
      dash=filled.toFixed(2)+' '+c.toFixed(2);
      show=faDigits(pct>=10?pct.toFixed(0):pct.toFixed(1));
      sub='مصرف‌شده';
    }}
    wrap.innerHTML='<svg class="donut" viewBox="0 0 '+size+' '+size+'" width="'+size+'" height="'+size+'" aria-hidden="true">'
      +'<circle cx="'+(size/2)+'" cy="'+(size/2)+'" r="'+r+'" fill="none" stroke="currentColor" stroke-width="'+stroke+'" class="donut-track"/>'
      +'<circle cx="'+(size/2)+'" cy="'+(size/2)+'" r="'+r+'" fill="none" stroke="'+(colors[tone]||colors.muted)+'" stroke-width="'+stroke+'"'
      +' stroke-linecap="round" stroke-dasharray="'+dash+'" transform="rotate(-90 '+(size/2)+' '+(size/2)+')"/>'
      +'<text x="50%" y="47%" text-anchor="middle" class="donut-num">'+show+(pct!=null?'٪':'')+'</text>'
      +'<text x="50%" y="60%" text-anchor="middle" class="donut-sub">'+sub+'</text></svg>';
  }}
  function usageUrl(){{
    var p=location.pathname.replace(/\\/info\\/?$/,'');
    return p.replace(/\\/?$/,'')+'/usage';
  }}
  function pollUsage(){{
    if(document.visibilityState==='hidden') return;
    fetch(usageUrl(),{{headers:{{'Accept':'application/json'}},credentials:'same-origin',cache:'no-store'}})
      .then(function(r){{return r.ok?r.json():null;}})
      .then(paintUsage)
      .catch(function(){{}});
  }}
  pollUsage();
  setInterval(pollUsage,5000);
}})();
</script>
<!--/email_off-->
</body>
</html>"""
