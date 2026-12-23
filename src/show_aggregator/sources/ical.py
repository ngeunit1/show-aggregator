"""An iCalendar feed published by the venue."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import icalendar
import recurring_ical_events

from ..clean import shorten
from ..models import RawEvent, clean_text, normalize_title
from ..spec import Venue
from ..store import MAX_ALL_DAY_SPAN
from .base import RunContext, SourceError, SourceResult


def _text(component: icalendar.cal.Component, name: str) -> str | None:
    value = component.get(name)
    if value is None:
        return None
    if isinstance(value, list):
        value = value[0]
    return clean_text(str(value))


def _categories(component: icalendar.cal.Component) -> list[str]:
    value = component.get("CATEGORIES")
    if value is None:
        return []
    groups = value if isinstance(value, list) else [value]
    names: list[str] = []
    for group in groups:
        for cat in getattr(group, "cats", [group]):
            name = clean_text(str(cat))
            if name and name not in names:
                names.append(name)
    return names


def _recurring_uids(calendar: icalendar.Calendar) -> set[str]:
    """UIDs that describe a series, so each occurrence needs its own identity."""
    counts: dict[str, int] = {}
    series: set[str] = set()
    for component in calendar.walk("VEVENT"):
        uid = _uid(component) or ""
        counts[uid] = counts.get(uid, 0) + 1
        if component.get("RRULE") is not None or component.get("RDATE") is not None:
            series.add(uid)
    series.update(uid for uid, count in counts.items() if count > 1)
    return series


def _blocks(lines: list[bytes], name: bytes) -> list[tuple[int, int]]:
    """Line ranges (first, one past last) of each ``BEGIN:name`` ... ``END:name`` block.

    One pass over the lines: a BEGIN that is never closed yields nothing, and
    costs nothing either (a pattern search would scan to the end of the file
    for each one).
    """
    begin, end = b"BEGIN:" + name, b"END:" + name
    found: list[tuple[int, int]] = []
    opened: int | None = None
    for number, line in enumerate(lines):
        bare = line.rstrip(b"\r")
        if bare == begin and opened is None:
            opened = number
        elif bare == end and opened is not None:
            found.append((opened, number + 1))
            opened = None
    return found


def _without(lines: list[bytes], ranges: list[tuple[int, int]]) -> list[bytes]:
    kept: list[bytes] = []
    at = 0
    for first, after in ranges:
        kept.extend(lines[at:first])
        at = after
    kept.extend(lines[at:])
    return kept


_UID_LINE = re.compile(rb"^UID[^:\r\n]*:[ \t]*([^\r\n]*)", re.MULTILINE)
_NO_UID = "no-uid@show-aggregator#"
"""Prefix of the UIDs given to events that have none; such a UID is never used as an identity."""


def load_calendar(body: bytes) -> tuple[icalendar.Calendar, list[str | None]]:
    """Parse a feed, tolerating the malformed properties real feeds contain.

    Alarms are dropped (they are irrelevant here and a common source of bad
    values). If the file still does not parse, it is rebuilt from its timezone
    and event blocks alone, and any event that will not parse on its own is
    skipped. Returns the calendar and the UID (None if it has none) of each
    event skipped.
    """
    lines = body.split(b"\n")
    lines = _without(lines, _blocks(lines, b"VALARM"))
    body = b"\n".join(lines)
    try:
        calendar = icalendar.Calendar.from_ical(body)
        return calendar, _drop_broken(calendar)
    except ValueError as first_error:
        head = b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//show-aggregator//salvage//EN\r\n"

        def block(first: int, after: int) -> bytes:
            return b"\n".join(lines[first:after]).rstrip(b"\r\n") + b"\r\n"

        zones = b"".join(block(*span) for span in _blocks(lines, b"VTIMEZONE"))
        good: list[bytes] = []
        skipped: list[str | None] = []
        for span in _blocks(lines, b"VEVENT"):
            text = block(*span)
            try:
                icalendar.Calendar.from_ical(head + zones + text + b"END:VCALENDAR\r\n")
            except ValueError:
                uid = _UID_LINE.search(text)
                skipped.append(uid.group(1).decode("utf-8", "replace").strip() or None if uid else None)
            else:
                good.append(text)
        if not good:
            raise SourceError(f"not a valid iCalendar file: {first_error}") from first_error
        calendar = icalendar.Calendar.from_ical(head + zones + b"".join(good) + b"END:VCALENDAR\r\n")
        return calendar, skipped + _drop_broken(calendar)


_TIME_PROPERTIES = ("DTSTART", "DTEND", "DURATION", "RRULE", "RDATE", "EXDATE", "RECURRENCE-ID")
_SINGLE = ("DTSTART", "DTEND", "DURATION", "RECURRENCE-ID", "UID")


def _uid(component: icalendar.cal.Component) -> str | None:
    value = component.get("UID")
    if isinstance(value, list):
        value = value[0] if value else None
    return (str(value).strip() or None) if value is not None else None


def _drop_broken(calendar: icalendar.Calendar) -> list[str | None]:
    """Remove events whose date properties cannot be used; returns the UID of each one removed.

    The parser keeps an unreadable value as a placeholder that raises only
    when used, and a property given twice as a list, so one bad event would
    otherwise fail the whole feed later.
    """
    def dated(item: object) -> bool:
        value = getattr(item, "dt", None)
        if isinstance(value, tuple):  # a period: (start, end or duration)
            value = value[0]
        return isinstance(value, date)

    def broken(component: icalendar.cal.Component) -> bool:
        if component.get("DTSTART") is None:
            return True
        if any(isinstance(component.get(name), list) for name in _SINGLE):
            return True
        for name in _TIME_PROPERTIES:
            value = component.get(name)
            values = value if isinstance(value, list) else [value]
            if any(type(item).__name__ == "vBroken" for item in values):
                return True
        # A value of the wrong kind (a time of day where a date belongs) parses, and fails later.
        if not dated(component["DTSTART"]):
            return True
        recurrence_id = component.get("RECURRENCE-ID")
        if recurrence_id is not None and not dated(recurrence_id):
            return True
        for name in ("RDATE", "EXDATE"):
            for group in _listed(component.get(name)):
                if not all(dated(item) for item in getattr(group, "dts", [])):
                    return True
        return False

    for component in calendar.subcomponents:
        # The revision number only matters between copies of one event; an unreadable one is
        # dropped rather than costing the event.
        if component.name == "VEVENT" and type(component.get("SEQUENCE")).__name__ in ("vBroken", "list"):
            del component["SEQUENCE"]
    events = [c for c in calendar.subcomponents if c.name == "VEVENT"]
    bad = [c for c in events if broken(c)]
    for component in bad:
        calendar.subcomponents.remove(component)
    return [_uid(component) for component in bad]


@dataclass
class Parsed:
    events: list[RawEvent] = field(default_factory=list)
    unread: list[str | None] = field(default_factory=list)
    """The UID of each event in the feed that could not be read (None where it had none)."""
    notes: list[str] = field(default_factory=list)
    open_ended: bool = False
    """The feed also holds events outside the window read, so it is the whole calendar."""
    reach: date | None = None
    """The last day among the feed's one-off events. The nights of a repeating entry run to the
    end of the window whatever the feed lists, so they say nothing about how far it reaches."""


def parse_calendar(body: bytes, venue: Venue, tz: ZoneInfo, first: date, last: date) -> Parsed:
    """Read a feed's events from ``first`` to ``last``, repeating events expanded."""
    parsed = Parsed()
    calendar, unreadable = load_calendar(body)
    too_frequent = _sanitize(calendar, tz, first)
    parsed.open_ended = _reaches_outside(calendar, first, last)
    series = _recurring_uids(calendar)
    occurrences, failed = _occurrences(calendar, first, last)
    unreadable.extend(None if uid.startswith(_NO_UID) else uid for uid in failed)
    for component in occurrences:
        uid = _uid(component)
        if uid and uid.startswith(_NO_UID):
            uid = None
        try:
            event = _event(component, uid, venue, tz, series)
        except (ValueError, OverflowError, TypeError, AttributeError):
            unreadable.append(uid)  # a date at the edge of what can be represented, or a value of the wrong kind
            continue
        if event is not None:
            parsed.events.append(event)
            if (_uid(component) or "") not in series and (parsed.reach is None or event.day > parsed.reach):
                parsed.reach = event.day
    parsed.events.sort(key=lambda event: (event.day, event.start.timestamp() if event.start else 0.0))
    if unreadable:
        parsed.notes.append(f"{len(unreadable)} event(s) in the feed could not be read and were skipped")
    if too_frequent:
        parsed.notes.append(
            f"{len(too_frequent)} repeating event(s) were skipped: they repeat more often than a show schedule would, or reach too far back to work out"
        )
    parsed.unread = unreadable + too_frequent
    return parsed


def _event(component: icalendar.cal.Component, uid: str | None, venue: Venue, tz: ZoneInfo, series: set[str]) -> RawEvent | None:
    title = _text(component, "SUMMARY")
    dtstart = component.get("DTSTART")
    if not title or dtstart is None:
        return None
    start_value = dtstart.dt
    dtend = component.get("DTEND")
    end_value = dtend.dt if dtend is not None else None
    # Only a cancellation is taken from STATUS. CONFIRMED says the entry is firm, not that the
    # show is unaffected: venues mark a sold-out or postponed night in the title and leave it.
    status = "cancelled" if str(component.get("STATUS") or "").upper() == "CANCELLED" else None
    location = _text(component, "LOCATION")
    room = None
    if location:
        ours, theirs = normalize_title(venue.name), normalize_title(location.split(",")[0])
        if theirs and theirs not in ours and ours not in theirs and len(location) <= 60:
            room = location
    common = dict(
        title=title,
        url=_text(component, "URL"),
        description=shorten(_text(component, "DESCRIPTION")),
        categories=_categories(component),
        room=room,
        status=status,
    )
    if isinstance(start_value, datetime):
        # A floating time (no zone) is venue-local wall-clock.
        start = start_value.replace(tzinfo=tz) if start_value.tzinfo is None else start_value.astimezone(tz)
        end = None
        if isinstance(end_value, datetime):
            end = end_value.replace(tzinfo=tz) if end_value.tzinfo is None else end_value.astimezone(tz)
            if end <= start:
                end = None  # no usable end (the expansion step reports a missing one as equal to the start)
        day = start.date()
        return RawEvent(day=day, start=start, end=end, source_id=_source_id(uid, day, series), **common)
    day = start_value
    end_day = None
    if isinstance(end_value, date) and not isinstance(end_value, datetime):
        last_day = end_value - timedelta(days=1)  # DTEND is exclusive for all-day events
        end_day = last_day if last_day > day else None
    return RawEvent(day=day, all_day=True, end_day=end_day, source_id=_source_id(uid, day, series), **common)


MAX_OCCURRENCES = 5000
MAX_EVENTS = 20_000
MAX_SERIES = 1000
MAX_PER_DAY = 4
MAX_EXTRA_DATES = 1000
MAX_BEFORE = 50_000
"""Occurrences one series may have between its start and the window: a daily event since 1890."""
MAX_BEFORE_TOTAL = 1_000_000
"""The same for the whole feed. Working out a series means stepping through it from its start."""
_FAST = {"SECONDLY", "MINUTELY", "HOURLY"}
_WIDENING = ("BYDAY", "BYMONTHDAY", "BYYEARDAY", "BYWEEKNO", "BYMONTH")


def _listed(value: object) -> list:
    return value if isinstance(value, list) else [value] if value is not None else []


def _per_day(rule: dict) -> int:
    count = 1
    for part in ("BYHOUR", "BYMINUTE", "BYSECOND"):
        count *= max(len(rule.get(part) or []), 1)
    return count


def _too_frequent(component: icalendar.cal.Component) -> bool:
    """A rule no show schedule has, which would expand into a flood or never end: more often
    than daily, more than a few times a day over all its rules, an interval that is not a
    positive whole number (INTERVAL=0 repeats the same instant for ever), or an enormous
    list of extra dates."""
    per_day = 0
    for rule in _listed(component.get("RRULE")):
        if any(str(freq).upper() in _FAST for freq in rule.get("FREQ") or []):
            return True
        if not all(isinstance(value, int) and value >= 1 for value in rule.get("INTERVAL") or [1]):
            return True
        per_day += _per_day(rule)
    if per_day > MAX_PER_DAY:  # BYHOUR=19,21 (two sets a night) and BYMINUTE=0;BYSECOND=0 are ordinary
        return True
    return sum(len(getattr(item, "dts", [])) for item in _listed(component.get("RDATE"))) > MAX_EXTRA_DATES


def _before_window(component: icalendar.cal.Component, first: date) -> float:
    """A generous estimate of how many times a series occurs between its start and ``first``."""
    value = component["DTSTART"].dt
    start = value.date() if isinstance(value, datetime) else value
    total = 0.0
    for rule in _listed(component.get("RRULE")):
        until = (rule.get("UNTIL") or [None])[0]
        until = until.date() if isinstance(until, datetime) else until
        stop = min(first, until) if isinstance(until, date) else first
        years = max((stop - start).days, 0) / 365.25
        freq = str((rule.get("FREQ") or ["YEARLY"])[0]).upper()
        interval = (rule.get("INTERVAL") or [1])[0]
        if freq == "DAILY" or (freq in ("MONTHLY", "YEARLY") and any(rule.get(part) for part in _WIDENING)):
            per_year = 366.0
        elif freq == "WEEKLY":
            per_year = 53.0 * min(max(len(rule.get("BYDAY") or []), 1), 7)
        else:
            per_year = 12.0 if freq == "MONTHLY" else 1.0
        estimate = years * per_year * _per_day(rule) / interval
        count = (rule.get("COUNT") or [None])[0]
        total += min(estimate, count) if isinstance(count, int) and count >= 0 else estimate
    return total


_OPEN_END = "X-SHOW-AGGREGATOR-NO-END"


def _repair_times(component: icalendar.cal.Component, tz: ZoneInfo) -> None:
    """Drop or align an end the expansion library would misread.

    Given an end before the start it swaps the two, and given a start and end
    of different kinds (one with a zone and one without, a date and a time)
    it converts one to match the other, which can move the start.
    """
    start = component["DTSTART"].dt

    def no_end_in_sight() -> None:
        # A placeholder end ("until further notice") is dropped, and the entry remembered as one
        # that has not ended: see ``_reaches_outside``.
        component.add(_OPEN_END, "TRUE")

    duration = component.get("DURATION")
    if duration is not None and (not isinstance(duration.dt, timedelta) or not timedelta(0) <= duration.dt <= MAX_ALL_DAY_SPAN):
        if isinstance(duration.dt, timedelta) and duration.dt > MAX_ALL_DAY_SPAN:
            no_end_in_sight()
        del component["DURATION"]  # negative, or a placeholder such as P99999999D
    if component.get("DTEND") is None:
        return
    end = component["DTEND"].dt
    timed = isinstance(start, datetime)
    if timed != isinstance(end, datetime):
        del component["DTEND"]
        return
    if not timed:
        if end - start > MAX_ALL_DAY_SPAN:
            no_end_in_sight()
        if end < start or end - start > MAX_ALL_DAY_SPAN:
            del component["DTEND"]  # before the start, or a placeholder such as 9999-12-31
        return
    local = lambda value: value.replace(tzinfo=tz) if value.tzinfo is None else value  # noqa: E731 - floating means venue-local
    if local(end) - local(start) > MAX_ALL_DAY_SPAN:
        no_end_in_sight()
    if local(end) < local(start) or local(end) - local(start) > MAX_ALL_DAY_SPAN:
        del component["DTEND"]
    elif (start.tzinfo is None) != (end.tzinfo is None):
        aligned = end.replace(tzinfo=tz) if end.tzinfo is None else end.astimezone(tz).replace(tzinfo=None)
        del component["DTEND"]
        component.add("DTEND", aligned)


def _set_uid(component: icalendar.cal.Component, value: str) -> None:
    if "UID" in component:
        del component["UID"]
    component.add("UID", value)


def _make_uids_distinct(events: list) -> None:
    """Give every event an id of its own where the feed did not.

    The expansion library treats events sharing a UID as one series and keeps
    one of them. Events with no UID get a placeholder (never used as an
    identity). Separate events that reuse a UID (no recurrence rule, no
    RECURRENCE-ID) have it extended with their start, and with a digest of
    their title when the start is shared too: never with their position.
    """
    groups: dict[str | None, list] = {}
    for component in events:
        groups.setdefault(_uid(component), []).append(component)
    for number, component in enumerate(groups.pop(None, []), 1):
        _set_uid(component, f"{_NO_UID}{number}")
    for uid, group in groups.items():
        plain = all(c.get("RRULE") is None and c.get("RDATE") is None and c.get("RECURRENCE-ID") is None for c in group)
        if len(group) < 2 or not plain:
            continue
        stamps = [component["DTSTART"].dt.isoformat() for component in group]
        taken: set[str] = set()
        for component, stamp in zip(group, stamps):
            new = f"{uid}#{stamp}"
            if stamps.count(stamp) > 1:
                new += "#" + hashlib.sha1((_text(component, "SUMMARY") or "").encode("utf-8")).hexdigest()[:8]
            base, n = new, 2
            while new in taken:  # the same event written out twice
                new = f"{base}#{n}"
                n += 1
            taken.add(new)
            _set_uid(component, new)


def _sanitize(calendar: icalendar.Calendar, tz: ZoneInfo, first: date) -> list[str | None]:
    """Repair or remove events the expansion step would mishandle; returns the UID of each one removed."""
    removed: list[str | None] = []
    reach_back = 0.0
    for component in [c for c in calendar.subcomponents if c.name == "VEVENT"]:
        # Alarms are gone already; anything else nested inside an event (another event, in a
        # malformed or hostile file) would be expanded by the recurrence library unchecked.
        component.subcomponents = []
        try:
            unusable = _too_frequent(component)
            before = 0.0 if unusable else _before_window(component, first)
            if not unusable and before <= MAX_BEFORE:
                _repair_times(component, tz)
        except (TypeError, ValueError, OverflowError, AttributeError, KeyError, IndexError):
            unusable = True
        if unusable or before > MAX_BEFORE:
            calendar.subcomponents.remove(component)
            removed.append(_uid(component))
            continue
        reach_back += before
    if reach_back > MAX_BEFORE_TOTAL:
        raise SourceError("the calendar's repeating events reach too far back, taken together, to work out")
    _make_uids_distinct([c for c in calendar.subcomponents if c.name == "VEVENT"])
    return removed


def _reaches_outside(calendar: icalendar.Calendar, first: date, last: date) -> bool:
    """Whether the feed holds an event that was over before the look-ahead window, or one beyond its end.

    A feed that holds only current and upcoming events may be an export of
    "the next N events", from which a far-off show drops out whenever a nearer
    one is added. One that also reaches outside the window is the whole
    calendar. An event still in progress (an exhibit that opened last month, a
    weekly series that began in the autumn) belongs in a "next N" export too,
    so only an event that has ended counts as one from before.
    """
    week_ago = first - timedelta(days=7)

    def day_of(value: object) -> date | None:
        return value.date() if isinstance(value, datetime) else value if isinstance(value, date) else None

    for component in calendar.subcomponents:
        if component.name != "VEVENT" or component.get("RECURRENCE-ID") is not None or component.get(_OPEN_END) is not None:
            continue
        start = day_of(component["DTSTART"].dt)
        if start is None:
            continue
        if start > last:
            return True
        rules = _listed(component.get("RRULE"))
        if rules or component.get("RDATE") is not None:
            # A series counts only if every rule says when it ended. (COUNT would need the
            # series worked out, and extra dates may lie anywhere.)
            ends = [day_of((rule.get("UNTIL") or [None])[0]) for rule in rules]
            if not rules or component.get("RDATE") is not None or any(end is None for end in ends):
                continue
            over = max(ends)  # type: ignore[type-var]
        else:
            end = component.get("DTEND")
            duration = component.get("DURATION")
            over = day_of(end.dt) if end is not None else None
            if over is None and duration is not None and isinstance(duration.dt, timedelta):
                over = day_of(component["DTSTART"].dt + duration.dt)
            over = max(over or start, start)
        if over < week_ago:
            return True
    return False


_EXPANSION_ERRORS = (ValueError, OverflowError, KeyError, TypeError, AttributeError, IndexError, ArithmeticError, RecursionError)


def _occurrences(calendar: icalendar.Calendar, first: date, last: date) -> tuple[list, list[str]]:
    """Every occurrence from ``first`` to ``last``, and the UID of each event that could not be worked out.

    Each event (a series together with its changed occurrences) is expanded on
    its own, so one with a rule or value the recurrence library rejects costs
    only itself, and is reported instead of being dropped silently. The limits
    ``_sanitize`` puts on each rule bound what any one of them can produce.
    """
    events = [c for c in calendar.subcomponents if c.name == "VEVENT"]
    if len(events) > MAX_EVENTS:
        raise SourceError(f"the calendar holds more than {MAX_EVENTS} events")
    if sum(1 for c in events if c.get("RRULE") is not None or c.get("RDATE") is not None) > MAX_SERIES:
        raise SourceError(f"the calendar holds more than {MAX_SERIES} repeating events")
    groups: dict[str, list] = {}
    for component in events:
        groups.setdefault(_uid(component) or "", []).append(component)
    found: list = []
    failed: list[str] = []
    stop = last + timedelta(days=1)
    declared_zone = calendar.get("X-WR-TIMEZONE")
    for uid, group in groups.items():
        single = icalendar.Calendar()
        if declared_zone is not None:
            single["X-WR-TIMEZONE"] = declared_zone  # the feed's own zone for its UTC and floating times
        for component in group:
            single.add_component(component)
        try:
            occurrences = recurring_ical_events.of(single, skip_bad_series=False).between(first, stop)
        except _EXPANSION_ERRORS:
            failed.append(uid)
            continue
        found.extend(occurrences)
        if len(found) > MAX_OCCURRENCES:
            raise SourceError(f"the calendar expands to more than {MAX_OCCURRENCES} events in the look-ahead window")
    return found, failed


def _source_id(uid: str | None, day: date, series: set[str]) -> str | None:
    if not uid:
        return None
    return f"{uid}#{day.isoformat()}" if uid in series else uid


def collect(venue: Venue, ctx: RunContext) -> SourceResult:
    tz = ctx.spec.timezone_of(venue)
    today = ctx.today(venue)
    horizon = today + timedelta(days=ctx.spec.defaults.horizon_days)
    result = SourceResult()
    unread: list[str | None] = []
    open_ended = True
    reach = today
    for url in venue.source.urls:
        page = ctx.fetcher.get(url, accept="text/calendar,*/*;q=0.5", robots=False)
        result.pages += 1
        if b"BEGIN:VCALENDAR" not in page.body[:4096].upper():
            raise SourceError(f"{url}: response is not an iCalendar file")
        parsed = parse_calendar(page.body, venue, tz, today, horizon)
        result.events.extend(parsed.events)
        result.notes.extend(parsed.notes)
        unread.extend(parsed.unread)
        open_ended = open_ended and parsed.open_ended
        reach = max(reach, parsed.reach or today)
    # A show whose entry could not be read is not thereby gone. Where the entry has an id the
    # store is told which; where it has none, nothing in this read is counted as missing.
    result.unread_ids = sorted({uid for uid in unread if uid})
    if any(uid is None for uid in unread):
        result.partial = True
    complete = venue.source.complete_feed
    if complete or (complete is None and open_ended):
        result.covered_until = horizon  # the whole calendar was read, so a show absent from it is gone
    else:
        result.listed_until = reach  # as far as the feed's own entries go, not as far as a series repeats
    return result
