"""Time handling: everything is stored in one configured zone (Pacific by default)."""

from __future__ import annotations

import re
from datetime import date, datetime, time, timezone, timedelta
from zoneinfo import ZoneInfo

_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_tz: ZoneInfo = ZoneInfo("America/Los_Angeles")


def set_zone(name: str) -> None:
    global _tz
    _tz = ZoneInfo(name)


def zone() -> ZoneInfo:
    return _tz


def now() -> datetime:
    return datetime.now(_tz).replace(microsecond=0)


def now_iso() -> str:
    return now().isoformat()


def today() -> date:
    return now().date()


def parse(value) -> datetime:
    """Parse a datetime from ISO 8601 text, a date, a datetime or Unix seconds/milliseconds.

    Naive values are taken to be in the configured zone. A bare date becomes local noon,
    so it stays on the same calendar day in any nearby zone.
    """
    if value is None:
        raise ValueError("no time given")
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        dt = datetime.combine(value, time(12, 0))
    elif isinstance(value, (int, float)):
        seconds = value / 1000 if value > 10**11 else value
        dt = datetime.fromtimestamp(seconds, tz=timezone.utc)
    elif isinstance(value, str):
        text = value.strip()
        if _DATE_ONLY.match(text):
            dt = datetime.combine(date.fromisoformat(text), time(12, 0))
        else:
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            dt = datetime.fromisoformat(text)
    else:
        raise ValueError(f"cannot read a time from {value!r}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_tz)
    return dt.astimezone(_tz).replace(microsecond=0)


def to_store(value) -> tuple[str, int]:
    """Return (ISO text in the configured zone, Unix seconds)."""
    dt = parse(value)
    return dt.isoformat(), int(dt.timestamp())


def parse_date(value) -> date:
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    if isinstance(value, str) and _DATE_ONLY.match(value.strip()):
        return date.fromisoformat(value.strip())
    return parse(value).date()


def local_date_of_ts(ts: int) -> date:
    return datetime.fromtimestamp(ts, tz=_tz).date()


def days_since(ts: int | None, as_of: date | None = None) -> int | None:
    if ts is None:
        return None
    return ((as_of or today()) - local_date_of_ts(ts)).days


def quarter_label(ts: int) -> str:
    d = local_date_of_ts(ts)
    return f"{d.year}-Q{(d.month - 1) // 3 + 1}"


_MONTHS = {m: i for i, m in enumerate(("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct",
                                       "Nov", "Dec"), 1)}
_NAMED_DATE = re.compile(r"\b(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.?\s+(\d{1,2})"
                         r"(?:\s*[-\u2013]\s*(\d{1,2}))?(?:,?\s+(\d{4}))?(?![\w%])")


def named_dates(text: str | None, near: date) -> list[date]:
    """The dates a note names, such as "Fri Dec 4" or "Jan 25-26" (its last day).

    Without a year, the year that puts the date closest to near is used. Impossible dates are left out."""
    out = []
    for month, first, last, year in _NAMED_DATE.findall(text or ""):
        years = [int(year)] if year else [near.year - 1, near.year, near.year + 1]
        found = []
        for y in years:
            try:
                found.append(date(y, _MONTHS[month], int(last or first)))
            except ValueError:
                continue
        if found:
            out.append(min(found, key=lambda d: abs((d - near).days)))
    return out


def add_days(d: date, n: int) -> date:
    return d + timedelta(days=n)
