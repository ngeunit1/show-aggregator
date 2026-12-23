"""Helpers shared by the sources that read listings with a model."""

from __future__ import annotations

from datetime import date, timedelta
from zoneinfo import ZoneInfo

from ..extract import ExtractedEvent, ExtractionCache, ExtractionRequest
from ..models import RawEvent, clean_text, normalize_title
from ..spec import Venue
from ..timeutil import localize, parse_clock, parse_date
from .base import RunContext, SourceError


def require_extractor(ctx: RunContext):
    if ctx.extractor is None:
        raise SourceError("this venue is read with a model, and model use is switched off for this run")
    return ctx.extractor


def request_for(venue: Venue, ctx: RunContext, source_url: str) -> ExtractionRequest:
    return ExtractionRequest(
        venue_name=venue.name,
        timezone=str(ctx.spec.timezone_of(venue)),
        today=ctx.today(venue),
        source_url=source_url,
        tier=ctx.spec.tier_of(venue),
        effort=ctx.spec.effort_of(venue),
        hints=venue.source.hints,
    )


def open_cache(venue: Venue, ctx: RunContext) -> ExtractionCache:
    path = ctx.cache_dir / f"{venue.id}.json" if ctx.cache_dir is not None else None
    return ExtractionCache.load(path, ctx.spec.llm.cache_days, ctx.now, read_only=not ctx.save_cache)


def _checked_url(value: str | None, source_text: str | None) -> str | None:
    """Keep a URL only if it is well formed and, for page text, really present in it.

    Models occasionally assemble a plausible link; a link that is not in the
    page is dropped rather than published.
    """
    value = clean_text(value)
    if not value:
        return None
    if value.startswith("www."):
        value = "https://" + value
    # Script data often writes links JSON-escaped (https:\/\/...), and the model may copy one
    # either way; compare, and publish, the plain form.
    value = value.replace("\\/", "/")
    if not value.startswith(("http://", "https://")) or " " in value:
        return None
    if source_text is not None and value not in source_text and value not in source_text.replace("\\/", "/"):
        return None
    return value


def to_raw(item: ExtractedEvent, tz: ZoneInfo, source_text: str | None = None) -> RawEvent | None:
    """Convert a model-extracted event to a RawEvent; None if the date is unusable."""
    title = clean_text(item.title)
    day = parse_date(item.date)
    if not title or day is None:
        return None
    doors_clock = parse_clock(item.doors_time)
    start_clock = parse_clock(item.start_time) or doors_clock
    start = localize(day, start_clock, tz) if start_clock else None
    doors = localize(day, doors_clock, tz) if doors_clock and start else None
    small_hours = start_clock is not None and start_clock.hour < 6
    # "Saturday: doors 11pm, show 12:30am". The model keeps the date the listing files the show
    # under and says whether that is the night before. Evening doors ahead of a start in the
    # small hours say the same thing even if the model did not.
    evening_doors = bool(doors and start and doors > start and doors_clock.hour >= 12)  # type: ignore[union-attr]
    if start and small_hours and (item.starts_after_midnight or evening_doors):
        start = localize(day + timedelta(days=1), start_clock, tz)  # type: ignore[arg-type]
        if doors_clock and doors_clock.hour < 6 and doors_clock <= start_clock:  # type: ignore[operator]
            doors = localize(day + timedelta(days=1), doors_clock, tz)  # doors in the small hours too
    if doors and start and doors > start:
        doors = None
    end = None
    end_clock = parse_clock(item.end_time)
    if start and end_clock:
        end = localize(day, end_clock, tz)
        if end <= start:
            end += timedelta(days=1)
    # The store keeps an end date only if it is a believable one.
    end_day = parse_date(item.end_date) if start is None else None
    return RawEvent(
        title=title,
        day=day,
        start=start,
        end=end,
        end_day=end_day,
        doors=doors,
        all_day=start is None,
        price=clean_text(item.price),
        url=_checked_url(item.url, source_text),
        ticket_url=_checked_url(item.ticket_url, source_text),
        description=clean_text(item.description),
        categories=[item.category] if item.category and item.category != "other" else [],
        age=clean_text(item.age),
        room=clean_text(item.room),
        status=item.status,
    )


def in_window(events: list[RawEvent], today: date, horizon: date) -> tuple[list[RawEvent], int]:
    """Drop events outside the plausible window; returns the kept list and the drop count.

    A date far in the past or future is the usual sign of a wrong inferred year.
    """
    kept = [e for e in events if today - timedelta(days=1) <= e.day <= horizon]
    return kept, len(events) - len(kept)


def dedupe(events: list[RawEvent]) -> list[RawEvent]:
    seen: dict[tuple, RawEvent] = {}
    for event in events:
        key = (normalize_title(event.title), event.day, event.start)
        if key not in seen:
            seen[key] = event
    return list(seen.values())
