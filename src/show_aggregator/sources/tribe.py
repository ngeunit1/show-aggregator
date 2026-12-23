"""WordPress "The Events Calendar" REST API (``/wp-json/tribe/events/v1``)."""

from __future__ import annotations

import html
import json
from datetime import datetime, timedelta
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

from ..clean import plain_text, shorten
from ..fetch import same_site
from ..models import RawEvent, clean_text, normalize_title
from ..spec import Venue
from .base import RunContext, SourceError, SourceResult

API_PATH = "/wp-json/tribe/events/v1/events"
MAX_PAGES = 20
PER_PAGE = 50


def api_endpoint(url: str) -> str:
    """The events endpoint for a configured URL (site root or the endpoint itself)."""
    if "/wp-json/" in url:
        return url.split("?", 1)[0]
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}{API_PATH}"


def _wall_clock(value: object, tz: ZoneInfo) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    if not 1971 <= parsed.year <= 9000:
        return None  # 0000-00-00 and 0001-01-01 are how an unset date comes out
    return parsed.replace(tzinfo=tz)


def _room(item: dict, venue: Venue) -> str | None:
    place = item.get("venue")
    if not isinstance(place, dict):
        return None
    name = clean_text(html.unescape(str(place.get("venue") or "")))
    if not name:
        return None
    ours, theirs = normalize_title(venue.name), normalize_title(name)
    if not theirs or theirs in ours or ours in theirs:
        return None
    return name


def parse_event(item: dict, venue: Venue, tz: ZoneInfo) -> RawEvent | None:
    """Convert one API event. Times are read as venue-local wall-clock.

    The site's own ``timezone`` field is ignored on purpose: staff type local
    times, and a WordPress install left on UTC would otherwise shift every show.
    """
    title = clean_text(html.unescape(str(item.get("title") or "")))
    start = _wall_clock(item.get("start_date"), tz)
    if not title or start is None:
        return None
    end = _wall_clock(item.get("end_date"), tz)
    all_day = bool(item.get("all_day"))
    description = item.get("description") or item.get("excerpt") or ""
    description = shorten(plain_text(description)) if description else None
    image = item.get("image")
    categories = [
        name
        for cat in item.get("categories") or []
        if isinstance(cat, dict) and (name := clean_text(html.unescape(str(cat.get("name") or ""))))
    ]
    return RawEvent(
        title=title,
        day=start.date(),
        start=None if all_day else start,
        end=None if all_day else end,
        end_day=end.date() if all_day and end and end.date() > start.date() else None,
        all_day=all_day,
        price=clean_text(html.unescape(str(item.get("cost") or ""))),
        url=clean_text(str(item.get("url") or "")),
        ticket_url=clean_text(str(item.get("website") or "")),
        description=description,
        categories=categories,
        room=_room(item, venue),
        image_url=image.get("url") if isinstance(image, dict) else None,
        source_id=str(item["id"]) if item.get("id") is not None else None,
    )


def collect(venue: Venue, ctx: RunContext) -> SourceResult:
    tz = ctx.spec.timezone_of(venue)
    today = ctx.today(venue)
    horizon = today + timedelta(days=ctx.spec.defaults.horizon_days)
    endpoint = api_endpoint(venue.source.urls[0])
    query = urlencode({"per_page": PER_PAGE, "start_date": f"{today} 00:00:00", "end_date": f"{horizon} 23:59:59"})
    url: str | None = f"{endpoint}?{query}"
    result = SourceResult()
    while url and result.pages < MAX_PAGES:
        page = ctx.fetcher.get(url, accept="application/json", robots=ctx.spec.robots_of(venue))
        result.pages += 1
        try:
            data = json.loads(page.body)
        except ValueError as exc:
            raise SourceError(f"{url}: response is not JSON") from exc
        if not isinstance(data, dict) or not isinstance(data.get("events"), list):
            raise SourceError(f"{url}: no 'events' list in the response")
        for item in data["events"]:
            event = parse_event(item, venue, tz) if isinstance(item, dict) else None
            if event is not None:
                result.events.append(event)
        following = data.get("next_rest_url")
        url = following if isinstance(following, str) and following else None
        if url and not same_site(url, endpoint):
            result.notes.append("the API's next page is on another site and was not followed")
            result.partial = True
            url = None
    if url:
        result.notes.append(f"stopped after {MAX_PAGES} pages; later events were not read")
        result.partial = True
    if not result.partial:
        result.covered_until = horizon  # the API was asked for, and returned, everything up to here
    return result
