"""Sustained resource alerts with independent sampling for each server category."""
import asyncio
import base64
import hashlib
import io
import json
import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from typing import Literal
from sqlalchemy import select
from app.models.site_setting import SiteSetting

from cryptography.fernet import Fernet
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.api.backup import get_session_admin_only
from app.core.config import get_settings
from app.core.database import AsyncSessionLocal
from app.services import backup_telegram as tg
from app.services.resource_sources import collect

router = APIRouter(prefix="/api/admin/resource-alerts", dependencies=[Depends(get_session_admin_only)])
CONFIG = "resource_alerts_config"
STATE = "resource_alerts_state"
BOT_STATE = "resource_alerts_bot_state"
PERIODIC_STATE = "resource_alerts_periodic_state"
REPORT_BUTTON = "📊 گزارش فوری"
INTERVAL = 20
Kind = Literal["cluster", "worker", "panel"]
LABELS = {"cluster": "کلاستر", "worker": "ورکر", "panel": "پنل"}
logger = logging.getLogger("astra.resources")


class Settings(BaseModel):
    kinds: list[Kind] = Field(default_factory=lambda: list(LABELS), min_length=1, max_length=3)
    enabled: bool = False
    chat_id: str = ""
    token: str = Field(default="", max_length=210)
    cpu: int = Field(default=90, ge=1, le=100)
    ram: int = Field(default=80, ge=1, le=100)
    minutes: int = Field(default=2, ge=1, le=60)
    report_interval_minutes: int = Field(default=0, ge=0, le=1440)
    ping_limit_ms: int = Field(default=0, ge=0, le=3000)


def cipher():
    key = hashlib.sha256(("resource-alerts:" + get_settings().SECRET_KEY).encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key))


async def read(key):
    async with AsyncSessionLocal() as db:
        return json.loads(await tg._get_setting(db, key) or "{}")


async def write(key, value):
    async with AsyncSessionLocal() as db:
        await tg._set_setting(db, key, json.dumps(value, ensure_ascii=False))
        await db.commit()


def public(cfg):
    values = Settings(**{k: v for k, v in cfg.items() if k != "token"}).model_dump(exclude={"token"})
    return dict(**values, has_token=bool(cfg.get("token")))


@router.get("")
async def status():
    keys = [CONFIG, *(state_key(k) for k in LABELS)]
    async with AsyncSessionLocal() as db:
        values = {s.key: json.loads(s.value) for s in await db.scalars(
            select(SiteSetting).where(SiteSetting.key.in_(keys))
        )}
    cfg = values.get(CONFIG, {})
    states = [values.get(state_key(k), {}) for k in cfg.get("kinds", LABELS)]
    current = [s for s in states if s.get("revision") == cfg.get("revision")]
    return {"settings": public(cfg), "rows": [r for s in current for r in s.get("rows", [])],
            "delivery_error": any(s.get("delivery_error") for s in current)}


async def validated(body, saved=None):
    cfg = body.model_dump()
    cfg["kinds"] = list(dict.fromkeys(body.kinds))
    needs_destination = body.enabled or body.report_interval_minutes > 0
    try:
        if body.token.strip():
            raw = tg.normalize_bot_token(body.token)
            cfg["token"] = cipher().encrypt(raw.encode()).decode()
        else:
            saved = await read(CONFIG) if saved is None else saved
            cfg["token"] = saved.get("token", "")
        if needs_destination or body.chat_id.strip():
            cfg["chat_id"] = tg.normalize_chat_id(body.chat_id)
        if needs_destination and not cfg["token"]:
            raise ValueError("توکن ربات را وارد کنید")
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return cfg


@router.put("")
async def save(body: Settings):
    saved = await read(CONFIG)
    cfg = await validated(body, saved)
    cfg["revision"] = time.time_ns()
    if cfg["report_interval_minutes"]:
        schedule_fields = ("report_interval_minutes", "chat_id", "token", "kinds")
        same_schedule = all(cfg[key] == saved.get(key) for key in schedule_fields)
        cfg["report_started_at"] = (
            saved.get("report_started_at") if same_schedule else None
        ) or time.time()
    await write(CONFIG, cfg)
    return public(cfg)


async def send(cfg, message):
    token = cipher().decrypt(cfg["token"].encode()).decode()
    target = {"chat_id": cfg["chat_id"]}
    if str(cfg["chat_id"]).isdigit():
        target["reply_markup"] = {
            "keyboard": [[{"text": REPORT_BUTTON}]],
            "resize_keyboard": True,
            "is_persistent": True,
        }
    if len(message.encode("utf-16-le")) // 2 <= 4096:
        await tg._tg_api(token, "sendMessage", data={**target, "text": message}, timeout=10)
        return
    title = message.splitlines()[0]
    if "reply_markup" in target:
        target["reply_markup"] = json.dumps(target["reply_markup"], ensure_ascii=False)
    data = io.BytesIO(message.encode("utf-8-sig"))
    await tg._tg_api(token, "sendDocument", data={**target, "caption": title},
                     files={"document": ("astra-report.txt", data, "text/plain")}, timeout=15)


@router.post("/test")
async def test(body: Settings):
    cfg = await validated(body.model_copy(update={"enabled": True}))
    try:
        await send(cfg, "✅ پیام آزمایشی پایش منابع آسترا\nارتباط ربات با مقصد برقرار است.")
    except Exception:
        raise HTTPException(400, "ارسال ناموفق بود. توکن، آیدی و شروع ربات با /start را بررسی کنید.") from None
    return {"ok": True}


def evaluate(row, cfg, previous):
    now = row["time"]
    messages = []
    row["metrics"] = {}
    ping_limit = cfg.get("ping_limit_ms", 0)
    thresholds = [
        ("cpu", cfg["cpu"], "CPU", "٪"),
        ("ram", cfg["ram"], "RAM", "٪"),
    ]
    if ping_limit:
        thresholds.append(("ping_ms", ping_limit, "پینگ از آسترا", " ms"))
        if row.get("kind") == "panel":
            name = row.get("worker_name") or "ورکر"
            thresholds.append(("worker_ping_ms", ping_limit, f"پینگ از {name}", " ms"))
    for key, limit, label, unit in thresholds:
        old = previous.get("metrics", {}).get(key, {})
        if key == "worker_ping_ms" and previous.get("worker_name") != row.get("worker_name"):
            old = {}
        active = old.get("sent", False)
        metric = {"sent": active}
        row["metrics"][key] = metric
        if row.get(key) is None:
            continue
        value = row[key]
        continuous = 0 < now - previous.get("time", 0) <= INTERVAL * 2
        if value >= limit:
            start = old.get("since", now) if continuous else now
            metric.update(since=start, peak=max(value, old.get("peak", value) if continuous else value))
            if active or now - start < cfg["minutes"] * 60:
                continue
            messages.append((key, True, f"🔴 {label}  {value:.1f}{unit}  (حد {limit}{unit})"))
        elif active:
            low = old.get("low", now) if continuous else now
            metric["low"] = low
            if now - low >= INTERVAL:
                messages.append((key, False, f"🟢 {label}  {value:.1f}{unit}  عادی شد"))
    return messages


def state_key(kind):
    return f"{STATE}_{kind}"


def format_report(kind, batch, minutes=None, *, periodic=False):
    instant = minutes is None
    stamp = datetime.fromtimestamp(max(r["time"] for r, _ in batch), ZoneInfo("Asia/Tehran"))
    if instant:
        title = "📊 گزارش دوره‌ای" if periodic else "📊 گزارش فوری"
    elif any(high for _, changes in batch for _, high, _ in changes):
        title = f"🔴 مصرف بالا برای {minutes} دقیقه"
    else:
        title = "🟢 بازگشت به حالت عادی"
    parts = [f"{title} | {LABELS[kind]}\n🕒 {stamp:%H:%M:%S} تهران"]
    for row, changes in batch:
        if instant:
            details = row.get("error") or f"CPU  {row['cpu']:.1f}٪    RAM  {row['ram']:.1f}٪"
        else:
            details = "\n".join(message for _, _, message in changes)
        alert_keys = {key for key, _, _ in changes}
        paths = (
            ("ping_ms", "ping_error", "آسترا"),
            ("worker_ping_ms", "worker_ping_error", row.get("worker_name") or "ورکر"),
        )
        for field, error_field, source in paths:
            if field in row and field not in alert_keys:
                latency = row[field]
                ping = f"{latency:g} ms" if latency is not None else row.get(error_field) or "ناموفق"
                details += f"\nپینگ از {source} · {ping}"
        parts.append(f"{row['name'][:85]}  •  {row['host'][:75]}\n{details}")
    return "\n\n".join(parts)


async def deliver(cfg, kind, events, *, instant=False):
    if not events:
        return True
    if not instant and (await read(CONFIG)).get("revision") != cfg["revision"]:
        return False
    try:
        await send(cfg, format_report(kind, events, None if instant else cfg["minutes"]))
    except Exception:
        return False
    for row, changes in events:
        for key, sent, _ in changes:
            row["metrics"][key]["sent"] = sent
    return True


@router.post("/report/{kind}")
async def report(kind: Kind, body: Settings):
    if kind not in body.kinds:
        raise HTTPException(400, "این دسته انتخاب نشده است")
    cfg = await validated(body.model_copy(update={"enabled": True}))
    return await collect_and_send(cfg, kind)


@router.post("/sample")
async def sample_all_resources():
    cfg = await read(CONFIG)
    groups = await asyncio.gather(*(collect(kind) for kind in cfg.get("kinds", LABELS)))
    rows = [row for group in groups for row in group]
    for row in rows:
        row["metrics"] = {"cpu": {}, "ram": {}}
    return rows


@router.post("/sample/{kind}/{item_id}")
async def sample_resource(kind: Kind, item_id: int):
    rows = await collect(kind, item_id=item_id)
    if not rows:
        raise HTTPException(404, "این مورد فعال یا موجود نیست")
    row = rows[0]
    row["metrics"] = {"cpu": {}, "ram": {}}
    return row


async def collect_and_send(cfg, kind):
    rows = await collect(kind)
    for row in rows:
        row["metrics"] = {"cpu": {}, "ram": {}}
    sent = await deliver(cfg, kind, [(row, []) for row in rows], instant=True)
    return {"rows": rows, "sent": sent and bool(rows)}


async def send_periodic_category(cfg, kind):
    snapshot = await read(state_key(kind))
    rows = snapshot.get("rows", [])
    if (snapshot.get("revision") != cfg["revision"] or not rows
            or any("ping_ms" not in row or kind == "panel" and "worker_ping_ms" not in row
                   for row in rows)
            or time.time() - min(row["time"] for row in rows) > INTERVAL * 2):
        rows = await collect(kind)
    current = await read(CONFIG)
    if current.get("report_started_at") != cfg["report_started_at"]:
        return False
    if rows:
        message = format_report(kind, [(row, []) for row in rows], periodic=True)
        await send(cfg, message)
    return True


async def periodic_cycle(cfg, now):
    every = cfg.get("report_interval_minutes", 0) * 60
    start = cfg.get("report_started_at")
    if not every or not start:
        return 5
    slot = int((now - start) // every)
    next_slot = start + (slot + 1) * every
    if slot < 1:
        return max(1, min(5, next_slot - now))
    state = await read(PERIODIC_STATE)
    delivered = set(state.get("delivered", [])) if state.get("slot") == slot and state.get("start") == start else set()
    pending = [kind for kind in cfg.get("kinds", LABELS) if kind not in delivered]
    if pending:
        if state.get("slot") == slot and state.get("start") == start:
            retry_at = state.get("retry_at", 0)
            if now < retry_at:
                return max(1, min(5, next_slot - now, retry_at - now))
        results = await asyncio.gather(
            *(send_periodic_category(cfg, kind) for kind in pending),
            return_exceptions=True,
        )
        for kind, sent in zip(pending, results):
            if sent is True:
                delivered.add(kind)
        await write(PERIODIC_STATE, {"start": start, "slot": slot,
                                      "delivered": sorted(delivered),
                                      "retry_at": time.time() + 30})
    return max(1, min(5, next_slot - time.time()))


async def monitor_periodic():
    while True:
        delay = 5
        try:
            delay = await periodic_cycle(await read(CONFIG), time.time())
        except Exception as exc:
            logger.warning("resource periodic report failed (%s)", type(exc).__name__)
        await asyncio.sleep(delay)


def bot_command(update, chat_id):
    message = update.get("message") or {}
    chat = message.get("chat") or {}
    sender = message.get("from") or {}
    if chat.get("type") != "private" or str(chat.get("id")) != chat_id or str(sender.get("id")) != chat_id:
        return None
    text = (message.get("text") or "").strip()
    if text == "/start":
        return "start"
    if text in (REPORT_BUTTON, "/report"):
        return "report"
    return None


async def poll_bot(cfg, state):
    token = cipher().decrypt(cfg["token"].encode()).decode()
    fingerprint = hashlib.sha256(token.encode()).hexdigest()
    offset = state.get("offset", 0) if state.get("bot") == fingerprint else 0
    target = str(cfg["chat_id"])
    if state.get("bot") != fingerprint or state.get("keyboard_chat") != target:
        await send(cfg, "برای دریافت آخرین وضعیت، دکمهٔ «گزارش فوری» را بزنید.")
        state = {"bot": fingerprint, "offset": offset, "keyboard_chat": target}
        await write(BOT_STATE, state)
    response = await tg._tg_api(token, "getUpdates", data={
        "offset": offset, "timeout": 12, "allowed_updates": ["message"], "limit": 50,
    }, timeout=17)
    updates = response.get("result") or []
    if not updates:
        return state
    next_state = {**state, "offset": max(u["update_id"] for u in updates) + 1}
    await write(BOT_STATE, next_state)
    current = await read(CONFIG)
    if current.get("revision") != cfg.get("revision"):
        return next_state
    commands = {bot_command(u, target) for u in updates
                if time.time() - (u.get("message") or {}).get("date", 0) < 120}
    if "report" in commands:
        await asyncio.gather(*(collect_and_send(cfg, k) for k in cfg.get("kinds", LABELS)))
    elif "start" in commands:
        await send(cfg, "برای دریافت آخرین وضعیت، دکمهٔ «گزارش فوری» را بزنید.")
    return next_state


async def monitor_bot():
    state = await read(BOT_STATE)
    while True:
        try:
            cfg = await read(CONFIG)
            if cfg.get("token") and str(cfg.get("chat_id", "")).isdigit():
                state = await poll_bot(cfg, state)
            else:
                await asyncio.sleep(5)
        except Exception as exc:
            logger.warning("resource bot polling failed (%s)", type(exc).__name__)
            state = await read(BOT_STATE)
            await asyncio.sleep(15)


def next_check(rows, cfg, started, now):
    # Recheck at the first pending deadline instead of rounding up to a poll tick.
    due = started + INTERVAL
    for row in rows:
        for metric in row["metrics"].values():
            if "since" in metric and not metric["sent"]:
                end = metric["since"] + cfg["minutes"] * 60
                if end > now or row["time"] < end:
                    due = min(due, end)
    return max(1, due - now)


async def cycle(cfg, kind):
    started = time.time()
    key = state_key(kind)
    prev = await read(key)
    if not prev:
        prev = await read(STATE)
    prior = {r["key"]: r for r in prev.get("rows", [])} if prev.get("revision") == cfg["revision"] else {}
    rows = await collect(kind)
    events = []
    for row in rows:
        previous = prior.get(row["key"], {})
        changes = evaluate(row, cfg, previous)
        if row.get("error"):
            last_good = previous.get("last_good")
            if "cpu" in previous:
                last_good = {k: previous[k] for k in ("cpu", "ram", "time")}
            if last_good:
                row["last_good"] = last_good
        if changes:
            events.append((row, changes))
    success = await deliver(cfg, kind, events)
    await write(key, {"rows": rows, "revision": cfg["revision"], "delivery_error": not success})
    return next_check(rows, cfg, started, time.time())


async def monitor_kind(kind):
    while True:
        delay = 5
        try:
            cfg = await read(CONFIG)
            if cfg.get("enabled") and kind in cfg.get("kinds", LABELS):
                delay = await cycle(cfg, kind)
        except Exception as exc:
            logger.warning("resource monitor %s failed (%s)", kind, type(exc).__name__)
        await asyncio.sleep(delay)


async def monitor_loop():
    await asyncio.gather(monitor_bot(), monitor_periodic(), *(monitor_kind(kind) for kind in LABELS))
