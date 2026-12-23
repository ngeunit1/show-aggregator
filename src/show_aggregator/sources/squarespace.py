"""A Squarespace events page, read from the event list markup every Squarespace site shares.

Squarespace also offers a ``?format=json`` view of the same collection, but
its standard robots.txt disallows that view, so the public page is read
instead: it carries the same data in stable, machine-readable markup.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from bs4 import Tag

from ..clean import absolute_link, make_soup, plain_text, shorten
from ..fetch import Page
from ..models import RawEvent, clean_text, normalize_title
from ..spec import Venue
from ..timeutil import localize, parse_clock, parse_date
from .base import RunContext, SourceError, SourceResult

EVENT = "article.eventlist-event"


TIME_MARKUP = (
    ".eventlist-meta .event-time-24hr",
    ".eventlist-meta .event-time-localized",
    ".eventlist-meta .event-time-12hr",
    ".eventlist-meta-time",
    ".eventlist-datetag-time .event-time-24hr",
    ".eventlist-datetag-time",
)


def _clocks(article: Tag) -> list[time]:
    """The clock times in an event's details, in document order, from whichever markup the template uses.

    An event that ends on another day has its start and end in separate
    elements, so every match of the first selector that yields a time is read.
    A match nested inside another one is skipped, or its time would count twice.
    """
    for selector in TIME_MARKUP:
        scopes = article.select(selector)
        clocks: list[time] = []
        for scope in scopes:
            if any(other is not scope and other in scope.parents for other in scopes):
                continue
            texts = [t.get_text(" ", strip=True) for t in (scope.find_all("time") or [scope])]
            clocks.extend(clock for text in texts if (clock := parse_clock(text)))
        if clocks:
            return clocks
    return []


def parse_event(article: Tag, venue: Venue, tz: ZoneInfo, page_url: str) -> RawEvent | None:
    link = article.select_one("a.eventlist-title-link") or article.select_one(".eventlist-title a")
    title = clean_text(link.get_text(" ") if link else None)
    days = [d for tag in article.select("time.event-date") if (d := parse_date(str(tag.get("datetime") or "")[:10]))]
    if not title or not days:
        return None
    day: date = days[0]
    last_day = days[-1] if days[-1] > day else None
    clocks = _clocks(article)
    start: datetime | None = localize(day, clocks[0], tz) if clocks else None
    end: datetime | None = None
    if start is not None and len(clocks) > 1 and (last_day is not None or clocks[-1] != clocks[0]):
        end = localize(last_day or day, clocks[-1], tz)
        if end <= start and last_day is None:
            end += timedelta(days=1)  # a show that runs past midnight
    room = None
    place = article.select_one(".eventlist-meta-address")
    if place is not None:
        for extra in place.select("a"):
            extra.extract()
        name = clean_text(place.get_text(" "))
        if name:
            ours, theirs = normalize_title(venue.name), normalize_title(name)
            if theirs and theirs not in ours and ours not in theirs:
                room = name
    excerpt = article.select_one(".eventlist-excerpt")
    image = article.select_one("img.eventlist-thumbnail")
    item = article.select_one("[data-item-id]")
    return RawEvent(
        title=title,
        day=day,
        start=start,
        end=end,
        end_day=last_day if start is None else None,
        all_day=start is None,
        url=absolute_link(page_url, str(link.get("href") or "")) if link else None,
        description=shorten(plain_text(excerpt.get_text(" "))) if excerpt else None,
        categories=[name for a in article.select(".eventlist-cats a") if (name := clean_text(a.get_text(" ")))],
        room=room,
        image_url=str(image.get("data-src") or image.get("src") or "") or None if image else None,
        source_id=str(item.get("data-item-id")) if item and item.get("data-item-id") else None,
    )


def events_in_page(page: Page, venue: Venue, tz: ZoneInfo) -> tuple[list[RawEvent], int]:
    """Upcoming events on the page, and how many event entries the page holds in all."""
    articles = make_soup(page.markup).select(EVENT)
    events = []
    for article in articles:
        if "eventlist-event--past" in (article.get("class") or []):
            continue
        event = parse_event(article, venue, tz, page.url)
        if event is not None:
            events.append(event)
    return events, len(articles)


def collect(venue: Venue, ctx: RunContext) -> SourceResult:
    tz = ctx.spec.timezone_of(venue)
    today = ctx.today(venue)
    horizon = today + timedelta(days=ctx.spec.defaults.horizon_days)
    result = SourceResult()
    for url in venue.source.urls:
        page = ctx.fetcher.fetch(url, venue.source.fetch, venue.source.browser, robots=ctx.spec.robots_of(venue))
        result.pages += 1
        events, entries = events_in_page(page, venue, tz)
        if not entries:
            raise SourceError(f"{url}: no Squarespace event list on this page (looked for {EVENT})")
        kept = [e for e in events if today - timedelta(days=1) <= e.day <= horizon]
        if len(kept) >= 4 and all(e.start is None for e in kept):
            result.notes.append("no show on this page has a readable time; every entry was stored as all-day")
        result.events.extend(kept)
    return result
