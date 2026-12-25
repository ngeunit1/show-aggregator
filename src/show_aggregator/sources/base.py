"""Shared plumbing for venue sources."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Callable

from ..clean import absolute_link, make_soup
from ..fetch import FetchError, Fetcher, Page, same_site
from ..models import RawEvent
from ..spec import Spec, Venue

if TYPE_CHECKING:
    from ..extract import Extractor

log = logging.getLogger(__name__)


class SourceError(Exception):
    """A venue's listing could not be read."""


@dataclass
class RunContext:
    spec: Spec
    fetcher: Fetcher
    now: datetime
    """Timezone-aware UTC time of this run."""
    extractor: "Extractor | None" = None
    cache_dir: Path | None = None
    save_cache: bool = True
    """False on a dry run: cached model results are used but nothing is written."""
    fresh_read: bool = False
    """Set per venue: read with the model again even if the page is unchanged."""

    def today(self, venue: Venue) -> date:
        return self.now.astimezone(self.spec.timezone_of(venue)).date()


@dataclass
class SourceResult:
    events: list[RawEvent] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    pages: int = 0
    llm_calls: int = 0
    cache_hits: int = 0
    partial: bool = False
    """Part of the listing could not be read, so absence from this result proves nothing."""
    covered_until: date | None = None
    """Set by a source that knows it read every event up to this day."""
    listed_until: date | None = None
    """The last day the listing itself reaches, when the events returned run further than that
    (the nights of a repeating calendar entry): the listing vouches only for the days before it."""
    cut_short: bool = False
    """The listing goes on past the configured page limit. If what was read is in date order the
    rest is all later, and the read is as good as complete up to its last show; if not, the
    unread pages may hold anything and the read counts as partial."""
    unread_ids: list[str] = field(default_factory=list)
    """Source ids of entries that are in the listing but could not be read: not to be counted as gone."""

    def note_listing(self, pages: "Listing") -> None:
        """Carry over what ``fetch_listing_pages`` found out about the listing's completeness."""
        self.notes.extend(pages.notes)
        self.partial = self.partial or pages.failed
        self.cut_short = self.cut_short or pages.cut_short


class Listing(list[Page]):
    """The listing pages that were fetched, and whether that is all of them."""

    def __init__(self) -> None:
        super().__init__()
        self.failed = False  # a further page exists and could not be fetched
        self.cut_short = False  # the listing continues beyond pagination.max_pages
        self.notes: list[str] = []


def _has_body(page: Page) -> bool:
    return bool(page.body.strip())


def fetch_listing_pages(venue: Venue, ctx: RunContext, has_content: Callable[[Page], bool] = _has_body) -> Listing:
    """Fetch every configured listing page, following pagination if set.

    A later page that fails does not fail the venue: the pages read so far are
    returned, and the result says that the listing is incomplete.
    ``has_content`` tells a numbered listing's real pages from the empty one
    past its end.
    """
    source = venue.source
    pages = Listing()
    seen: set[str] = set()

    def grab(url: str) -> Page | None:
        if url in seen:
            return None
        seen.add(url)
        page = ctx.fetcher.fetch(url, source.fetch, source.browser, robots=ctx.spec.robots_of(venue), timezone=str(ctx.spec.timezone_of(venue)))
        seen.add(page.url)
        pages.append(page)
        return page

    for start_url, may_be_missing in source.urls_on(ctx.today(venue)):
        try:
            page = grab(start_url)
        except FetchError as exc:
            if not may_be_missing:
                raise
            if exc.status not in (404, 410):  # not there yet is expected of a month ahead; anything else is a failed read
                pages.failed = True
                pages.notes.append(f"a later month's page could not be read: {exc}")
            continue
        pagination = source.pagination
        if page is None or pagination is None:
            continue
        limit_note = f"the listing continues beyond pagination.max_pages={pagination.max_pages}; the later pages were not read"
        if pagination.url_template:
            # One page more than is read is asked for, only to learn whether the listing goes on.
            # A page with nothing on it ends the listing only if the page after it has nothing
            # new either; otherwise it is a page that failed to fill in, and the read is incomplete.
            blank: tuple[int, Page] | None = None
            position = 0
            while position <= pagination.max_pages:
                number = pagination.start + position
                beyond = position >= pagination.max_pages - 1
                try:
                    extra = grab(pagination.url_template.format(page=number))
                except FetchError as exc:
                    if exc.status in (404, 410) or blank is not None:  # how a numbered listing usually ends
                        break
                    if beyond:
                        pages.cut_short = True  # no telling: say so rather than call the listing whole
                        pages.notes.append(f"could not tell whether the listing continues beyond pagination.max_pages={pagination.max_pages}: {exc}")
                    else:
                        pages.failed = True
                        pages.notes.append(f"listing page {number} could not be read: {exc}")
                    break
                if extra is None:
                    break
                pages.remove(extra)  # put back below if it is a page of the listing
                empty = not has_content(extra)
                repeat = extra.body == page.body or (blank is not None and extra.body == blank[1].body)
                if repeat or (empty and (blank is not None or beyond)):
                    break  # ran off the end of the listing
                if empty:
                    blank = (number, extra)
                    position += 1
                    continue
                if blank is not None:
                    pages.failed = True
                    pages.notes.append(f"listing page {blank[0]} came back without its list, though the page after it has one")
                    blank = None
                if beyond:
                    pages.cut_short = True
                    pages.notes.append(limit_note)
                    break
                pages.append(extra)
                page = extra
                position += 1
        elif pagination.next_selector:

            def next_link(current: Page) -> str | None:
                link = make_soup(current.markup).select_one(pagination.next_selector)
                href = absolute_link(current.url, link.get("href") if link else None)  # type: ignore[arg-type]
                return href if href and same_site(href, start_url) else None

            for _ in range(pagination.max_pages - 1):
                href = next_link(page)
                if not href:
                    break
                try:
                    next_page = grab(href)
                except FetchError as exc:
                    pages.failed = True
                    pages.notes.append(f"the next listing page could not be read: {exc}")
                    break
                if next_page is None:
                    break
                page = next_page
            else:
                following = next_link(page)
                if following and following not in seen:
                    pages.cut_short = True
                    pages.notes.append(limit_note)
    if not pages:
        raise SourceError("no listing page could be fetched")
    return pages


def detail_links(page: Page, venue: Venue) -> list[str]:
    """Links on a listing page that lead to per-event pages on the same site."""
    rule = venue.source.detail_links
    if rule is None:
        return []
    pattern = re.compile(rule.pattern) if rule.pattern else None
    soup = make_soup(page.markup)
    found: list[str] = []
    for anchor in soup.select(rule.selector):
        url = absolute_link(page.url, anchor.get("href"))  # type: ignore[arg-type]
        if not url or url in found or not same_site(url, page.url):
            continue
        if pattern and not pattern.search(url):
            continue
        found.append(url)
        if len(found) >= rule.max:
            break
    return found
