import os
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ALLOWED_TIMEZONES = (
    "system",
    "Europe/Berlin",
    "Europe/Zurich",
    "Europe/Vienna",
    "UTC",
    "America/New_York",
)

ALLOWED_DATETIME_FORMATS = (
    ("%d.%m.%Y %H:%M:%S", "DD.MM.YYYY HH:mm:ss"),
    ("%d.%m.%Y %H:%M", "DD.MM.YYYY HH:mm"),
    ("%Y-%m-%d %H:%M:%S", "YYYY-MM-DD HH:mm:ss"),
    ("%m/%d/%Y %I:%M %p", "MM/DD/YYYY hh:mm A"),
)
ALLOWED_DATETIME_FORMAT_KEYS = {fmt for fmt, _ in ALLOWED_DATETIME_FORMATS}

_ACTIVE_TZ: str = "system"
_ACTIVE_FMT: str = "%d.%m.%Y %H:%M:%S"


def set_active_datetime_config(tz_setting: str, dt_format: str) -> None:
    global _ACTIVE_TZ, _ACTIVE_FMT
    _ACTIVE_TZ = tz_setting if tz_setting in ALLOWED_TIMEZONES else "system"
    _ACTIVE_FMT = dt_format if dt_format in ALLOWED_DATETIME_FORMAT_KEYS else "%d.%m.%Y %H:%M:%S"


def get_active_datetime_config() -> tuple[str, str]:
    return _ACTIVE_TZ, _ACTIVE_FMT


def resolve_zoneinfo(tz_setting: str | None = None) -> ZoneInfo:
    setting = (tz_setting or _ACTIVE_TZ or "system").strip()
    if setting == "system":
        target = os.environ.get("TZ", "").strip() or "Europe/Berlin"
    else:
        target = setting
    try:
        return ZoneInfo(target)
    except ZoneInfoNotFoundError:
        return ZoneInfo("UTC")


def now_local_dt(tz_setting: str | None = None) -> datetime:
    return datetime.now(timezone.utc).astimezone(resolve_zoneinfo(tz_setting))


def format_dt(
    value: Any,
    tz_setting: str | None = None,
    fmt: str | None = None,
    empty_default: str = "–",
) -> str:
    if value is None:
        return empty_default
    raw = str(value).strip()
    if not raw:
        return empty_default

    dt: datetime | None = None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        for candidate in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                dt = datetime.strptime(raw[:19], candidate)
                break
            except ValueError:
                continue

    if dt is None:
        return raw

    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)

    local_dt = dt.astimezone(resolve_zoneinfo(tz_setting))
    active_fmt = fmt or _ACTIVE_FMT or "%d.%m.%Y %H:%M:%S"
    return local_dt.strftime(active_fmt)


def format_duration(value: Any, lang: str = "de") -> str:
    """Format a duration in seconds or an ISO entered_at timestamp as a human-readable string."""
    if value is None or value == "":
        return "–"

    seconds: int
    if isinstance(value, (int, float)):
        seconds = max(0, int(value))
    else:
        raw = str(value).strip()
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            seconds = max(0, int((datetime.now(timezone.utc) - dt).total_seconds()))
        except ValueError:
            return "–"

    if seconds < 60:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes} Min." if lang == "de" else f"{minutes} min"
    hours = minutes // 60
    rem_min = minutes % 60
    if hours < 24:
        if lang == "de":
            return f"{hours} Std. {rem_min} Min." if rem_min else f"{hours} Std."
        return f"{hours}h {rem_min}m" if rem_min else f"{hours}h"
    days = hours // 24
    rem_hours = hours % 24
    if lang == "de":
        return f"{days} T {rem_hours} Std." if rem_hours else f"{days} T"
    return f"{days}d {rem_hours}h" if rem_hours else f"{days}d"
