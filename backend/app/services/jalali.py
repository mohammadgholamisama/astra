"""Minimal Gregorian → Jalali converter (no external deps)."""

_MONTHS = (
    "فروردین",
    "اردیبهشت",
    "خرداد",
    "تیر",
    "مرداد",
    "شهریور",
    "مهر",
    "آبان",
    "آذر",
    "دی",
    "بهمن",
    "اسفند",
)

# datetime.weekday(): Monday=0 … Sunday=6 → Persian labels
_WEEKDAYS = (
    "دوشنبه",
    "سه‌شنبه",
    "چهارشنبه",
    "پنجشنبه",
    "جمعه",
    "شنبه",
    "یکشنبه",
)

_FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def to_fa_digits(value: str | int | float) -> str:
    return str(value).translate(_FA_DIGITS)


def gregorian_to_jalali(gy: int, gm: int, gd: int) -> tuple[int, int, int]:
    g_d_m = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    if gy > 1600:
        jy = 979
        gy -= 1600
    else:
        jy = 0
        gy -= 621
    gy2 = gy + 1 if gm > 2 else gy
    days = (
        (365 * gy)
        + ((gy2 + 3) // 4)
        - ((gy2 + 99) // 100)
        + ((gy2 + 399) // 400)
        - 80
        + gd
        + g_d_m[gm - 1]
    )
    jy += 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm = 1 + days // 31
        jd = 1 + (days % 31)
    else:
        jm = 7 + (days - 186) // 30
        jd = 1 + ((days - 186) % 30)
    return jy, jm, jd


def tehran_period_starts(now):
    """Start of the current day, Saturday-based week, and Jalali month/year."""
    from datetime import timedelta
    from zoneinfo import ZoneInfo

    day = now.astimezone(ZoneInfo("Asia/Tehran")).replace(
        hour=0, minute=0, second=0, microsecond=0,
    )
    _, month, month_day = gregorian_to_jalali(day.year, day.month, day.day)
    days_before_month = min(month - 1, 6) * 31 + max(month - 7, 0) * 30
    return {
        "today": day,
        "week": day - timedelta(days=(day.weekday() - 5) % 7),
        "month": day - timedelta(days=month_day - 1),
        "year": day - timedelta(days=days_before_month + month_day - 1),
    }


def _as_datetime(value):
    """Best-effort parse datetime / unix / ISO string → aware UTC datetime."""
    from datetime import datetime, timezone

    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, (int, float)):
        ts = float(value)
        if ts <= 0:
            return None
        # ms timestamps occasionally appear
        if ts > 1e12:
            ts /= 1000.0
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    else:
        s = str(value).strip()
        if not s:
            return None
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _to_tehran(dt):
    try:
        from zoneinfo import ZoneInfo

        return dt.astimezone(ZoneInfo("Asia/Tehran"))
    except Exception:  # noqa: BLE001
        return dt.astimezone()


def format_jalali_from_dt(
    dt,
    *,
    with_time: bool = True,
    with_weekday: bool = False,
) -> str:
    """Format a datetime as Jalali (Asia/Tehran); empty/invalid → «نامشخص»."""
    parsed = _as_datetime(dt)
    if parsed is None:
        return "نامشخص"
    local = _to_tehran(parsed)
    jy, jm, jd = gregorian_to_jalali(local.year, local.month, local.day)
    month = _MONTHS[jm - 1]
    date_part = f"{to_fa_digits(jd)} {month} {to_fa_digits(jy)}"
    if with_weekday:
        wd = _WEEKDAYS[local.weekday()]
        date_part = f"{wd} {date_part}"
    if with_time:
        hm = to_fa_digits(f"{local.hour:02d}:{local.minute:02d}")
        return f"{date_part} · {hm}"
    return date_part


def format_jalali_day_month(dt=None) -> str:
    """Short Jalali + time for promo ``#Time`` — e.g. «۱۰ آذر ۲۲:۳۰» (Tehran)."""
    from datetime import datetime, timezone

    parsed = _as_datetime(dt) if dt is not None else datetime.now(timezone.utc)
    if parsed is None:
        parsed = datetime.now(timezone.utc)
    local = _to_tehran(parsed)
    _jy, jm, jd = gregorian_to_jalali(local.year, local.month, local.day)
    hm = to_fa_digits(f"{local.hour:02d}:{local.minute:02d}")
    return f"{to_fa_digits(jd)} {_MONTHS[jm - 1]} {hm}"


def format_jalali_from_unix(
    ts: int | None,
    *,
    with_time: bool = True,
    with_weekday: bool = False,
) -> str:
    if not ts or int(ts) <= 0:
        return "بدون انقضا"
    return format_jalali_from_dt(
        int(ts), with_time=with_time, with_weekday=with_weekday
    )
