"""schema.org Event objects embedded in pages as JSON-LD."""

from __future__ import annotations

import html
import json
import logging
import re
from datetime import datetime, timedelta
from typing import Any, Iterator
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

from ..clean import make_soup, plain_text, shorten
from ..fetch import FetchError, Page
from ..models import RawEvent, clean_text, normalize_title
from ..spec import Venue
from ..timeutil import is_date_only, parse_clock, parse_date, parse_iso
from .base import RunContext, SourceResult, detail_links, fetch_listing_pages

log = logging.getLogger(__name__)

MAX_DEPTH = 8
CURRENCY = {"USD": "$", "CAD": "CA$", "GBP": "£", "EUR": "€"}


def _is_event_type(value: Any) -> bool:
    types = value if isinstance(value, list) else [value]
    return any(isinstance(t, str) and (t.split("/")[-1].endswith("Event") or t.split("/")[-1] == "Festival") for t in types)


def _walk(node: Any, depth: int = 0) -> Iterator[dict]:
    if depth > MAX_DEPTH:
        return
    if isinstance(node, list):
        for item in node:
            yield from _walk(item, depth + 1)
    elif isinstance(node, dict):
        if _is_event_type(node.get("@type")):
            yield node
        for key, value in node.items():
            if key in ("superEvent", "location", "offers", "performer", "organizer", "image"):
                continue
            if isinstance(value, (dict, list)):
                yield from _walk(value, depth + 1)


def extract_blocks(markup: bytes | str) -> list[Any]:
    """Every parseable JSON-LD block in a page."""
    blocks: list[Any] = []
    for script in make_soup(markup).find_all("script", attrs={"type": lambda v: bool(v) and "ld+json" in v.lower()}):
        text = script.string or script.get_text() or ""
        text = text.strip()
        if not text:
            continue
        try:
            blocks.append(json.loads(text, strict=False))
        except ValueError:
            log.debug("skipping an unparseable JSON-LD block")
    return blocks


def _first(value: Any) -> Any:
    if isinstance(value, list):
        return value[0] if value else None
    return value


def _string(value: Any) -> str | None:
    value = _first(value)
    if isinstance(value, dict):
        value = value.get("name") or value.get("url") or value.get("@id")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        value = str(value)
    # Many sites HTML-escape text inside JSON-LD ("Romeo &#038; Juliet").
    return clean_text(html.unescape(value)) if isinstance(value, str) else None


def _money(amount: Any, currency: str | None) -> str | None:
    try:
        number = float(str(amount).replace(",", "").replace("$", ""))
    except (TypeError, ValueError):
        return clean_text(str(amount)) if isinstance(amount, str) else None
    if number == 0:
        return "Free"
    text = f"{number:.2f}".removesuffix(".00")
    symbol = CURRENCY.get((currency or "USD").upper())
    return f"{symbol}{text}" if symbol else f"{text} {currency}"


def _offers(value: Any) -> tuple[str | None, str | None, bool]:
    """Price text, ticket URL and whether every offer is sold out."""
    offers = [o for o in (value if isinstance(value, list) else [value]) if isinstance(o, dict)]
    if not offers:
        return None, None, False
    prices: list[float] = []
    labels: list[str] = []
    ticket_url = None
    sold = []
    for offer in offers:
        currency = offer.get("priceCurrency") if isinstance(offer.get("priceCurrency"), str) else None
        for field in ("price", "lowPrice", "highPrice"):
            if offer.get(field) in (None, ""):
                continue
            label = _money(offer[field], currency)
            if label and label not in labels:
                labels.append(label)
                try:
                    prices.append(float(str(offer[field]).replace(",", "").replace("$", "")))
                except ValueError:
                    pass
        ticket_url = ticket_url or (offer.get("url") if isinstance(offer.get("url"), str) else None)
        sold.append("soldout" in str(offer.get("availability") or "").lower().replace("_", ""))
    if len(labels) > 1 and len(prices) == len(labels):
        ordered = [label for _, label in sorted(zip(prices, labels))]
        price = f"{ordered[0]} – {ordered[-1]}"
    else:
        price = labels[0] if labels else None
    return price, ticket_url, bool(sold) and all(sold)


def parse_event(node: dict, venue: Venue, tz: ZoneInfo, page_url: str, assume_local: bool = False) -> RawEvent | None:
    title = _string(node.get("name"))
    start_text = _string(node.get("startDate"))
    if not title or not start_text:
        return None
    # Listing sites name an event "Artist @ Venue"; in the venue's own calendar that is noise.
    title = re.sub(rf"\s+(?:@|at)\s+{re.escape(venue.name)}\s*$", "", title, flags=re.IGNORECASE) or title
    if assume_local:
        start_text = _strip_offset(start_text)
    start = parse_iso(start_text, tz)
    day = start.date() if start else parse_date(start_text[:10])
    if day is None:
        return None
    end_text = _string(node.get("endDate"))
    if end_text and assume_local:
        end_text = _strip_offset(end_text)
    end = parse_iso(end_text, tz) if start else None
    end_day = None
    if start is None and end_text:
        last = parse_date(end_text[:10])
        end_day = last if last and last > day else None
    doors = None
    door_text = _string(node.get("doorTime"))
    if door_text and start:
        if assume_local:
            door_text = _strip_offset(door_text)
        doors = parse_iso(door_text, tz)
        if doors is None and (clock := parse_clock(door_text) or parse_clock(door_text[:5])):
            doors = datetime.combine(day, clock, tzinfo=tz)
    price, ticket_url, sold_out = _offers(node.get("offers"))
    status_text = str(_first(node.get("eventStatus")) or "").lower()
    if "cancel" in status_text:
        status = "cancelled"
    elif "postpone" in status_text:
        status = "postponed"
    elif sold_out:
        status = "sold_out"
    else:
        # EventScheduled (or no status) says nothing either way: the store may still find a
        # "SOLD OUT" or "POSTPONED" banner in the title.
        status = None
    description = shorten(plain_text(_string(node.get("description")) or ""))
    url = _string(node.get("url"))
    image = _first(node.get("image"))
    image_url = image.get("url") if isinstance(image, dict) else image
    room = None
    location = node.get("location")
    place = _string(location)
    if place and not place.startswith("http"):
        ours, theirs = normalize_title(venue.name), normalize_title(place)
        if theirs and theirs not in ours and ours not in theirs:
            room = place
    identifier = node.get("@id") if isinstance(node.get("@id"), str) else _string(node.get("identifier"))
    if identifier and identifier.startswith("_:"):
        identifier = None
    return RawEvent(
        title=title,
        day=day,
        start=start,
        end=end,
        end_day=end_day,
        doors=doors,
        all_day=start is None,
        price=price,
        url=urljoin(page_url, url) if url else None,
        ticket_url=urljoin(page_url, ticket_url) if ticket_url else None,
        description=description,
        age=_string(node.get("typicalAgeRange")),
        room=room,
        image_url=urljoin(page_url, image_url) if isinstance(image_url, str) and image_url else None,
        status=status,
        source_id=identifier,
    )


def _strip_offset(value: str) -> str:
    """Drop a trailing UTC offset so the time reads as local wall-clock."""
    if is_date_only(value) or "T" not in value:
        return value
    head, _, tail = value.partition("T")
    for sign in ("+", "-"):
        if sign in tail:
            tail = tail.split(sign, 1)[0]
    return f"{head}T{tail.rstrip('Zz')}"


def events_in_page(page: Page, venue: Venue, tz: ZoneInfo, assume_local: bool = False) -> list[RawEvent]:
    events: list[RawEvent] = []
    for block in extract_blocks(page.markup):
        for node in _walk(block):
            try:
                event = parse_event(node, venue, tz, page.url, assume_local)
            except (ValueError, OverflowError, TypeError):
                continue  # one malformed event must not cost the venue its other shows
            if event is not None:
                events.append(event)
    return events


def _dedupe(events: list[RawEvent]) -> list[RawEvent]:
    seen: dict[tuple, RawEvent] = {}
    for event in events:
        key = (normalize_title(event.title), event.start or event.day)
        kept = seen.get(key)
        # Prefer the richer record (detail pages usually carry more fields).
        if kept is None or len(event.model_dump_json()) > len(kept.model_dump_json()):
            seen[key] = event
    # A listing page that gives only a show's date and the show's own page that gives its time
    # describe one show, not an all-day entry and a timed one.
    timed = {(normalize_title(event.title), event.day) for event in seen.values() if event.start is not None}
    return [e for e in seen.values() if e.start is not None or e.end_day is not None or (normalize_title(e.title), e.day) not in timed]


def collect(venue: Venue, ctx: RunContext) -> SourceResult:
    tz = ctx.spec.timezone_of(venue)
    today = ctx.today(venue)
    horizon = today + timedelta(days=ctx.spec.defaults.horizon_days)
    assume_local = venue.source.assume_local_time
    result = SourceResult()
    found: list[RawEvent] = []
    pages = fetch_listing_pages(venue, ctx)
    result.note_listing(pages)
    visited = {page.url for page in pages}
    for page in pages:
        result.pages += 1
        found.extend(events_in_page(page, venue, tz, assume_local))
        for link in detail_links(page, venue):
            if link in visited:
                continue
            visited.add(link)
            try:
                detail = ctx.fetcher.fetch(
                    link, venue.source.fetch, venue.source.browser, robots=ctx.spec.robots_of(venue), timezone=str(tz)
                )
            except FetchError as exc:
                result.notes.append(f"detail page skipped: {exc}")
                result.partial = True
                continue
            result.pages += 1
            found.extend(events_in_page(detail, venue, tz, assume_local))
    events = [e for e in _dedupe(found) if today - timedelta(days=1) <= e.day <= horizon]
    timed = [e for e in events if e.start is not None]
    small_hours = [e for e in timed if 1 <= e.start.hour < 8]  # type: ignore[union-attr]
    if len(timed) >= 4 and len(small_hours) * 10 >= len(timed) * 6:
        result.notes.append(
            "most shows start between 1am and 8am local time; the site's UTC offsets look wrong "
            "(set source.assume_local_time: true)"
        )
    result.events = events
    return result
