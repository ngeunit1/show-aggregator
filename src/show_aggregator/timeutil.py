"""Date and time parsing helpers. All wall-clock values are venue-local."""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

UTC = timezone.utc

_DATE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_TIME_24 = re.compile(r"^(\d{1,2}):(\d{2})(?::\d{2})?$")
_TIME_12 = re.compile(r"^(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m?\.?$", re.IGNORECASE)
_ISO_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_date(value: str | None) -> date | None:
    if not value:
        return None
    match = _DATE.match(value.strip())
    if not match:
        return None
    try:
        return date(int(match[1]), int(match[2]), int(match[3]))
    except ValueError:
        return None


def parse_clock(value: str | None) -> time | None:
    """Parse ``19:30``, ``7:30 PM`` or ``7pm`` into a time; None if unusable."""
    if not value:
        return None
    text = value.strip().lower()
    if text in ("noon", "12 noon"):
        return time(12, 0)
    if text == "midnight":
        return time(0, 0)
    match = _TIME_24.match(text)
    if match:
        hour, minute = int(match[1]), int(match[2])
        if hour == 24 and minute == 0:
            hour = 0
        return time(hour, minute) if hour < 24 and minute < 60 else None
    match = _TIME_12.match(text)
    if match:
        hour, minute = int(match[1]), int(match[2] or 0)
        if not 1 <= hour <= 12 or minute >= 60:
            return None
        hour = hour % 12 + (12 if match[3].lower() == "p" else 0)
        return time(hour, minute)
    return None


def localize(day: date, clock: time, tz: ZoneInfo) -> datetime:
    return datetime.combine(day, clock, tzinfo=tz)


def is_date_only(value: str) -> bool:
    return bool(_ISO_DATE_ONLY.match(value.strip()))


def parse_iso(value: str | None, tz: ZoneInfo) -> datetime | None:
    """Parse an ISO 8601 datetime. A value without an offset is venue-local."""
    if not value:
        return None
    text = value.strip()
    if not text or is_date_only(text):
        return None
    text = text.replace(" ", "T", 1) if "T" not in text and " " in text else text
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    # Offsets written without a colon (+0500) are accepted by fromisoformat on 3.11+.
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=tz)
        return parsed.astimezone(tz)
    except (ValueError, OverflowError):  # OverflowError: a placeholder date at the edge of the calendar
        return None


def to_utc(value: datetime | None) -> datetime | None:
    return value.astimezone(UTC) if value is not None else None


def end_after(start: datetime, end: datetime | None, default_minutes: int) -> datetime:
    """A usable end time: the given one if it is after the start, else a default length."""
    if end is not None and end > start:
        # Guard against nonsense spans from bad data; shows do not last days.
        if end - start <= timedelta(hours=18):
            return end
    return start + timedelta(minutes=default_minutes)
