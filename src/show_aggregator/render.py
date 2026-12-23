"""Render the store into iCalendar feeds: per venue, city, region, and everything.

Output is deterministic. A feed's bytes change only when one of its events
changes, so publishing produces a commit only when there is real news.
"""

from __future__ import annotations

import html
import json
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

import icalendar

from .models import Event
from .spec import Spec, Venue
from .store import VenueState, believable_end
from .timeutil import UTC

log = logging.getLogger(__name__)

PRODID = "-//show-aggregator//Venue Shows//EN"
REFRESH = timedelta(hours=6)


@dataclass
class Feed:
    kind: str  # "all" | "region" | "city" | "venue"
    id: str
    name: str
    path: str  # relative to the output directory, POSIX style
    events: int
    parent: str | None = None


def _clock(moment: datetime) -> str:
    hour = moment.hour % 12 or 12
    return f"{hour}:{moment.minute:02d} {'AM' if moment.hour < 12 else 'PM'}"


def summary(event: Event, venue: Venue, aggregate: bool) -> str:
    title = event.title
    lowered = title.lower()
    if not event.listed:
        title = f"No longer listed: {title}"
    elif event.status == "cancelled" and "cancel" not in lowered:
        title = f"CANCELLED: {title}"
    elif event.status == "postponed" and "postponed" not in lowered:
        title = f"POSTPONED: {title}"
    elif event.status == "sold_out" and "sold out" not in lowered:
        title = f"{title} (sold out)"
    return f"{title} @ {venue.name}" if aggregate else title


def description(event: Event, venue: Venue, spec: Spec) -> str:
    tz = spec.timezone_of(venue)
    lines: list[str] = []
    if not event.listed:
        since = f" since {event.unlisted_since.isoformat()}" if event.unlisted_since else ""
        lines.append(f"This show no longer appears on the venue's listing{since}. It may be cancelled, moved or sold out; check with the venue.")
    elif event.status == "cancelled":
        lines.append("The venue lists this show as cancelled.")
    elif event.status == "postponed":
        lines.append("The venue lists this show as postponed.")
    elif event.status == "sold_out":
        lines.append("Sold out.")
    if event.doors:
        lines.append(f"Doors: {_clock(event.doors.astimezone(tz))}")
    if event.price:
        lines.append(f"Price: {event.price}")
    if event.age:
        lines.append(f"Ages: {event.age}")
    if event.room:
        lines.append(f"Room: {event.room}")
    if event.description:
        lines.append(event.description)
    if event.ticket_url:
        lines.append(f"Tickets: {event.ticket_url}")
    if event.url:
        lines.append(f"Details: {event.url}")
    return "\n".join(lines)


def location(venue: Venue) -> str:
    return ", ".join(part for part in (venue.name, venue.address) if part)


def _vevent(event: Event, venue: Venue, spec: Spec, aggregate: bool) -> icalendar.Event:
    item = icalendar.Event()
    item.add("uid", event.uid)
    item.add("dtstamp", event.last_modified.astimezone(UTC))
    if event.all_day or event.start is None:
        # A placeholder end date (some sites write 9999-12-31) is not an end date: it can
        # neither overflow nor paint the calendar for years.
        last_day = believable_end(event.day, event.end_day) or event.day
        item.add("dtstart", event.day)
        item.add("dtend", last_day + timedelta(days=1))
    else:
        item.add("dtstart", event.start.astimezone(UTC))
        item.add("dtend", (event.end or event.start + timedelta(minutes=spec.duration_of(venue))).astimezone(UTC))
    item.add("summary", summary(event, venue, aggregate))
    item.add("location", location(venue))
    text = description(event, venue, spec)
    if text:
        item.add("description", text)
    link = event.url or event.ticket_url
    if link:
        item.add("url", link)
    if event.categories:
        item.add("categories", event.categories)
    item.add("status", "CANCELLED" if event.status == "cancelled" or not event.listed else "CONFIRMED")
    item.add("transp", "TRANSPARENT")
    item.add("created", event.first_seen.astimezone(UTC))
    item.add("last-modified", event.last_modified.astimezone(UTC))
    item.add("sequence", event.sequence)
    return item


def render_calendar(name: str, about: str, entries: list[tuple[Event, Venue]], spec: Spec, *, aggregate: bool, url: str | None = None) -> bytes:
    calendar = icalendar.Calendar()
    calendar.add("prodid", PRODID)
    calendar.add("version", "2.0")
    calendar.add("calscale", "GREGORIAN")
    calendar.add("method", "PUBLISH")
    calendar.add("x-wr-calname", name)
    calendar.add("name", name)
    calendar.add("x-wr-caldesc", about)
    calendar.add("x-wr-timezone", spec.defaults.timezone)
    calendar.add("refresh-interval", icalendar.vDuration(REFRESH), parameters={"VALUE": "DURATION"})
    calendar.add("x-published-ttl", icalendar.vDuration(REFRESH))
    if url:
        calendar.add("url", url)
    ordered = sorted(entries, key=lambda pair: (pair[0].start or datetime.combine(pair[0].day, datetime.min.time(), tzinfo=UTC), pair[0].uid))
    for event, venue in ordered:
        calendar.add_component(_vevent(event, venue, spec, aggregate))
    return calendar.to_ical()


def visible_events(state: VenueState, venue: Venue, spec: Spec, now: datetime) -> list[Event]:
    """Events that belong in a feed: not long past, not beyond the look-ahead."""
    today = now.astimezone(spec.timezone_of(venue)).date()
    earliest = now - timedelta(days=spec.defaults.keep_past_days)
    earliest_day = today - timedelta(days=spec.defaults.keep_past_days)
    latest_day = today + timedelta(days=spec.defaults.horizon_days)
    kept = []
    for event in state.events.values():
        if event.day > latest_day or event.day.year < 1971:
            continue  # beyond the look-ahead, or a placeholder date
        if event.start is not None:
            if (event.end or event.start) < earliest:
                continue
        elif (believable_end(event.day, event.end_day) or event.day) < earliest_day:
            continue
        kept.append(event)
    return kept


def _write_if_changed(path: Path, data: bytes) -> bool:
    if path.exists() and path.read_bytes() == data:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)
    return True


def _validate(data: bytes, expected: int, label: str) -> None:
    """Re-parse a rendered feed; a feed that does not round-trip is never written."""
    parsed = icalendar.Calendar.from_ical(data)
    count = len(parsed.walk("VEVENT"))
    if count != expected:
        raise ValueError(f"{label}: rendered {expected} events but the file parses to {count}")


def write_feeds(spec: Spec, states: dict[str, VenueState], out_dir: Path, now: datetime) -> tuple[list[Feed], int]:
    """Write every feed plus the index. Returns the feeds and how many files changed."""
    base = spec.publish.base_url if spec.publish else None
    venues = [v for v in spec.venues if v.enabled]
    per_venue: dict[str, list[tuple[Event, Venue]]] = {}
    for venue in venues:
        state = states.get(venue.id) or VenueState(venue_id=venue.id)
        per_venue[venue.id] = [(event, venue) for event in visible_events(state, venue, spec, now)]

    feeds: list[Feed] = []
    outputs: dict[str, bytes] = {}

    def emit(kind: str, ident: str, name: str, about: str, path: str, entries: list[tuple[Event, Venue]], aggregate: bool, parent: str | None = None) -> None:
        data = render_calendar(name, about, entries, spec, aggregate=aggregate, url=f"{base}/{path}" if base else None)
        _validate(data, len(entries), path)
        outputs[path] = data
        feeds.append(Feed(kind=kind, id=ident, name=name, path=path, events=len(entries), parent=parent))

    everything = [pair for venue in venues for pair in per_venue[venue.id]]
    emit("all", "all", spec.title, f"Upcoming shows at {len(venues)} venues.", "all.ics", everything, True)
    for region_id, region in spec.regions.items():
        region_venues = [v for v in venues if v.city in region.cities]
        if not region_venues:
            continue
        entries = [pair for v in region_venues for pair in per_venue[v.id]]
        emit("region", region_id, region.calendar_name or f"{region.name} Shows", f"Upcoming shows across {region.name}.", f"regions/{region_id}.ics", entries, True)
        for city_id, city in region.cities.items():
            city_venues = [v for v in region_venues if v.city == city_id]
            if not city_venues:
                continue
            entries = [pair for v in city_venues for pair in per_venue[v.id]]
            emit("city", city_id, city.calendar_name or f"{city.name} Shows", f"Upcoming shows in {city.name}.", f"cities/{city_id}.ics", entries, True, parent=region_id)
            for venue in city_venues:
                emit("venue", venue.id, venue.name, f"Upcoming shows at {location(venue)}.", f"venues/{venue.id}.ics", per_venue[venue.id], False, parent=city_id)

    outputs["feeds.json"] = (json.dumps([feed.__dict__ for feed in feeds], indent=1) + "\n").encode("utf-8")
    outputs["index.html"] = render_index(spec, feeds).encode("utf-8")
    outputs[".nojekyll"] = b""

    changed = sum(_write_if_changed(out_dir / path, data) for path, data in outputs.items())
    for folder in ("venues", "cities", "regions"):
        directory = out_dir / folder
        if directory.is_dir():
            for stale in directory.glob("*.ics"):
                if f"{folder}/{stale.name}" not in outputs:
                    stale.unlink()
                    changed += 1
    return feeds, changed


# -- index page -----------------------------------------------------------

_INDEX_CSS = """
:root { color-scheme: light dark; --fg: #1c1b1a; --muted: #6b6a67; --line: #dddbd6; --bg: #fbfaf7; --accent: #b3402a; }
@media (prefers-color-scheme: dark) { :root { --fg: #ecebe7; --muted: #a09e99; --line: #3a3936; --bg: #1a1918; --accent: #f08a6f; } }
body { font: 16px/1.5 system-ui, sans-serif; color: var(--fg); background: var(--bg); max-width: 44rem; margin: 2.5rem auto; padding: 0 1.25rem; }
h1 { font-size: 1.7rem; margin: 0 0 .25rem; } h2 { font-size: 1.2rem; margin: 2rem 0 .25rem; } h3 { font-size: 1rem; margin: 1.25rem 0 .25rem; }
p.lede, small { color: var(--muted); } ul { list-style: none; padding: 0; margin: 0; }
li { display: flex; gap: .75rem; align-items: baseline; padding: .35rem 0; border-bottom: 1px solid var(--line); }
li .name { flex: 1; } li .count { color: var(--muted); font-variant-numeric: tabular-nums; }
a { color: var(--accent); } a.sub { font-weight: 600; text-decoration: none; }
"""


def _feed_item(feed: Feed, base: str | None) -> str:
    if base:
        https = f"{base}/{feed.path}"
        subscribe = "webcal://" + https.split("://", 1)[1]
    else:
        https = subscribe = feed.path
    count = f"{feed.events} show{'' if feed.events == 1 else 's'}"
    return (
        f'<li><span class="name">{html.escape(feed.name)}</span><span class="count">{count}</span>'
        f'<a class="sub" href="{html.escape(subscribe)}">Subscribe</a><a href="{html.escape(https)}">.ics</a></li>'
    )


def render_index(spec: Spec, feeds: list[Feed]) -> str:
    base = spec.publish.base_url if spec.publish else None
    by_kind = {kind: [f for f in feeds if f.kind == kind] for kind in ("all", "region", "city", "venue")}
    parts = [
        "<!doctype html>",
        '<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>{html.escape(spec.title)}</title><style>{_INDEX_CSS}</style></head><body>",
        f"<h1>{html.escape(spec.title)}</h1>",
        '<p class="lede">Calendar feeds of upcoming shows. Subscribe to a region, a city or single venues. '
        "Pick one level: subscribing to a region and to a venue inside it shows the same events twice.</p>",
        "<ul>",
        *[_feed_item(feed, base) for feed in by_kind["all"]],
        "</ul>",
    ]
    for region in by_kind["region"]:
        parts += [f"<h2>{html.escape(spec.regions[region.id].name)}</h2>", "<ul>", _feed_item(region, base), "</ul>"]
        for city in (c for c in by_kind["city"] if c.parent == region.id):
            parts += [f"<h3>{html.escape(spec.city(city.id).name)}</h3>", "<ul>", _feed_item(city, base)]
            parts += [_feed_item(venue, base) for venue in by_kind["venue"] if venue.parent == city.id]
            parts.append("</ul>")
    parts.append("<p><small>Feeds refresh daily. Calendar apps re-read subscriptions on their own schedule, so changes can take some hours to appear.</small></p>")
    parts.append("</body></html>\n")
    return "\n".join(parts)
