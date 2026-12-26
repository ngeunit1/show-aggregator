"""A listing page read by a model: fetch, reduce to text, extract typed events."""

from __future__ import annotations

from datetime import timedelta, tzinfo

from ..clean import SCRIPT_CUT_NOTE, html_to_text, script_records, script_text
from ..extract import PROMPT_VERSION, content_key
from ..models import RawEvent
from ..fetch import Page
from ..spec import Source, Venue
from .base import RunContext, SourceError, SourceResult, fetch_listing_pages
from .modelread import dedupe, in_window, open_cache, request_for, require_extractor, to_raw

MIN_TEXT = 80


def page_text(page: Page, source: Source, zone: tzinfo) -> str:
    """Exactly what the model is given for one page. ``zone`` is the venue's time zone."""
    text = html_to_text(page.markup, page.url, source.content_selector)
    if source.include_scripts:
        data = script_text(page.markup, source.include_scripts)
        if data:
            text = f"{text}\n\nData embedded in the page's scripts:\n{data}".strip()
    if source.script_records:
        # Times that name a UTC offset are put on the venue's clock here, by arithmetic: a model
        # asked to convert them gets most right and some an hour out.
        records = script_records(page.markup, source.script_records, zone=zone, drop_offsets=source.assume_local_time)
        if records:
            text = f"{text}\n\nData records embedded in the page, one a line. Every time in them is local time at the venue:\n{records}".strip()
    return text


def collect(venue: Venue, ctx: RunContext) -> SourceResult:
    extractor = require_extractor(ctx)
    source = venue.source
    tz = ctx.spec.timezone_of(venue)
    today = ctx.today(venue)
    horizon = today + timedelta(days=ctx.spec.defaults.horizon_days)
    model_id = ctx.spec.llm.model_id(ctx.spec.tier_of(venue))
    result = SourceResult()
    cache = open_cache(venue, ctx)
    events: list[RawEvent] = []
    readable = 0
    blank: list[str] = []
    texts: dict[str, str] = {}

    def text_of(page: Page) -> str:
        if page.url not in texts:
            texts[page.url] = page_text(page, source, tz)
        return texts[page.url]

    try:
        # A numbered listing ends at the first page with nothing to read on it.
        pages = fetch_listing_pages(venue, ctx, lambda page: len(text_of(page)) >= MIN_TEXT)
        result.note_listing(pages)
        for page in pages:
            result.pages += 1
            text = text_of(page)
            if len(text) < MIN_TEXT:
                blank.append(page.url)
                continue
            readable += 1
            request = request_for(venue, ctx, page.url)
            key = content_key("text", PROMPT_VERSION, model_id, request.effort, request.hints or "", text)
            if SCRIPT_CUT_NOTE in text:
                result.notes.append("the page's script data was too long to read in full")
                result.partial = True
            extracted = None if ctx.fresh_read else cache.get(key)
            if extracted is None:
                extracted = extractor.extract_text(request, text)
                cache.put(key, extracted)
                result.llm_calls += 1
            else:
                result.cache_hits += 1
            if extracted.notes:
                result.notes.append(f"model: {extracted.notes}")
            events.extend(raw for item in extracted.events if (raw := to_raw(item, tz, text)) is not None)
    finally:
        cache.save()
    if not readable:
        hint = "" if source.fetch == "browser" else " (if the site builds its list with JavaScript, set fetch: browser)"
        raise SourceError(f"the listing page has almost no readable text{hint}")
    if blank:
        # The page loaded but its list did not: the shows on it are unread, not gone.
        result.partial = True
        result.notes.append(f"{len(blank)} listing page(s) had almost no readable text and were skipped: {', '.join(blank[:3])}")
    kept, dropped = in_window(dedupe(events), today, horizon)
    if dropped:
        result.notes.append(f"{dropped} extracted event(s) fell outside the date window and were dropped")
    result.events = kept
    return result
