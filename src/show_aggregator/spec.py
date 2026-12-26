"""The venue specification file: schema, loading and validation."""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

ModelTier = Literal["haiku", "sonnet", "opus"]
Effort = Literal["low", "medium", "high", "xhigh", "max"]
SourceType = Literal["ical", "tribe", "squarespace", "jsonld", "html", "images"]

SLUG = re.compile(r"^[a-z0-9][a-z0-9-]*$")
FIELD_NAME = re.compile(r"^[A-Za-z0-9_.$@:-]{1,60}$")

DEFAULT_MODELS: dict[str, str] = {
    "haiku": "claude-haiku-5-5",
    "sonnet": "claude-sonnet-5-6",
    "opus": "claude-opus-5-6",
}


class SpecError(Exception):
    """The spec file is missing, unreadable or invalid."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _check_patterns(patterns: list[str]) -> list[str]:
    for pattern in patterns:
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValueError(f"invalid regular expression {pattern!r}: {exc}") from exc
    return patterns


def _check_timezone(name: str | None) -> str | None:
    if name is None:
        return None
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"unknown timezone {name!r}") from exc
    return name


def _check_url(url: str) -> str:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError(f"{url!r} is not an http(s) URL")
    return url


DATE_FIELDS = ("{year}", "{month}")


def is_dated(url: str) -> bool:
    return any(field in url for field in DATE_FIELDS)


def dated(url: str, year: int, month: int) -> str:
    """Fill a source address that names a month, such as ``/calendars/{year}-{month}.png``."""
    return url.replace("{year}", f"{year:04d}").replace("{month}", f"{month:02d}")


class Filters(_Strict):
    """Regular expressions (case-insensitive, searched) that drop or keep events.

    An event is dropped when any ``exclude_*`` pattern matches. If any
    ``include_*`` list is non-empty, an event must match at least one include
    pattern to be kept.
    """

    exclude_title: list[str] = Field(default_factory=list)
    exclude_category: list[str] = Field(default_factory=list)
    include_title: list[str] = Field(default_factory=list)
    include_category: list[str] = Field(default_factory=list)

    @field_validator("exclude_title", "exclude_category", "include_title", "include_category")
    @classmethod
    def _valid(cls, value: list[str]) -> list[str]:
        return _check_patterns(value)

    def merged(self, other: "Filters") -> "Filters":
        return Filters(
            exclude_title=[*self.exclude_title, *other.exclude_title],
            exclude_category=[*self.exclude_category, *other.exclude_category],
            include_title=[*self.include_title, *other.include_title],
            include_category=[*self.include_category, *other.include_category],
        )


class Pagination(_Strict):
    """How to reach further listing pages. Give one of the two fields."""

    next_selector: str | None = None
    """CSS selector of the link to the next page."""
    url_template: str | None = None
    """URL containing ``{page}``, filled with ``start``, ``start + 1``, ..."""
    start: int = 2
    max_pages: int = Field(default=3, ge=1, le=30)

    @model_validator(mode="after")
    def _one_of(self) -> "Pagination":
        if bool(self.next_selector) == bool(self.url_template):
            raise ValueError("pagination needs exactly one of next_selector or url_template")
        if self.url_template and "{page}" not in self.url_template:
            raise ValueError("pagination.url_template must contain {page}")
        return self


class DetailLinks(_Strict):
    """Follow links from the listing page to per-event pages (jsonld only)."""

    selector: str = "a[href]"
    pattern: str | None = None
    """Regular expression the absolute link URL must match."""
    max: int = Field(default=60, ge=1, le=200)

    @field_validator("pattern")
    @classmethod
    def _valid(cls, value: str | None) -> str | None:
        if value:
            _check_patterns([value])
        return value


class BrowserOptions(_Strict):
    wait_for: str | None = None
    """CSS selector that must appear before the page is read."""
    wait_ms: int = Field(default=1500, ge=0, le=30000)
    scroll: bool = True
    """Scroll to the bottom to trigger lazy-loaded listings."""
    click: list[str] = Field(default_factory=list)
    """CSS selectors of buttons to press before reading, such as "view all" or "load more"."""
    click_repeat: int = Field(default=1, ge=1, le=30)
    """Press each button up to this many times, for as long as it stays visible."""


class Source(_Strict):
    type: SourceType
    url: str | None = None
    urls: list[str] = Field(default_factory=list)
    fetch: Literal["http", "browser"] = "http"
    browser: BrowserOptions = Field(default_factory=BrowserOptions)
    pagination: Pagination | None = None
    detail_links: DetailLinks | None = None
    assume_local_time: bool = False
    """jsonld, and html with script_records: read times as venue-local wall-clock even when
    they carry a UTC offset."""
    content_selector: str | None = None
    """CSS selector narrowing the page to the listing (html, images)."""
    include_scripts: str | None = None
    """html: regular expression; inline <script> blocks matching it are read too (for listings kept in page data)."""
    script_records: str | None = None
    """html: the name of a field. The JSON records in the page's inline scripts that have it are
    read too, in a fixed order, so that a listing kept as page data reads the same on every
    request (Next.js sites send theirs in a different order each time). Times in them that name
    a UTC offset are converted to the venue's local time before the model sees them."""
    months_ahead: int = Field(default=0, ge=0, le=6)
    """For a source address that carries ``{year}`` and ``{month}``: how many months after the
    current one to read as well. A later month that is not posted yet is passed over."""
    image_selector: str = "img"
    min_image_px: int = Field(default=400, ge=1)
    max_images: int = Field(default=12, ge=1, le=60)
    model: ModelTier | None = None
    effort: Effort | None = None
    hints: str | None = None
    """Extra guidance for the model, e.g. which part of the page lists shows."""
    respect_robots: bool | None = None
    """Override ``defaults.respect_robots`` for this venue. iCal feeds are never checked:
    reading a published calendar feed is a subscription, not a crawl."""
    complete_feed: bool | None = None
    """ical only: whether the feed lists every upcoming event, so that a show absent from it has
    been removed. Left unset, a feed counts as complete when it also holds events from before
    today or beyond the look-ahead; one holding only upcoming events may be a "next N events"
    export, and then only shows dated before its last event can be noticed as removed."""

    @model_validator(mode="after")
    def _normalize(self) -> "Source":
        urls = [*([self.url] if self.url else []), *self.urls]
        if not urls:
            raise ValueError("source needs url or urls")
        for url in urls:
            _check_url(dated(url, 2000, 1))
        self.urls = list(dict.fromkeys(urls))
        self.url = None
        if any(is_dated(url) for url in urls):
            if self.type not in ("html", "images", "jsonld"):
                raise ValueError(f"{{year}} and {{month}} in a source url only work for html, images and jsonld sources, not {self.type}")
        elif self.months_ahead:
            raise ValueError("months_ahead needs a source url that carries {year} and {month}")
        if self.include_scripts:
            _check_patterns([self.include_scripts])
        if self.script_records is not None and not FIELD_NAME.match(self.script_records):
            raise ValueError("script_records is the name of one field in the page's data, such as startsAt")
        if self.script_records and self.type != "html":
            raise ValueError("script_records only applies to html sources")
        if self.type in ("ical", "tribe", "squarespace"):
            if self.fetch != "http":
                raise ValueError(f"{self.type} sources are always fetched over plain http")
            if self.pagination or self.detail_links:
                raise ValueError(f"{self.type} sources take no pagination or detail_links")
        if self.detail_links and self.type != "jsonld":
            raise ValueError("detail_links only applies to jsonld sources")
        if self.complete_feed is not None and self.type != "ical":
            raise ValueError("complete_feed only applies to ical sources")
        if self.pagination and self.pagination.url_template:
            _check_url(self.pagination.url_template.replace("{page}", "1"))
        return self

    @property
    def needs_model(self) -> bool:
        return self.type in ("html", "images")

    def urls_on(self, today: date) -> list[tuple[str, bool]]:
        """The addresses to read on ``today``, each with whether it may be missing.

        An address that names a month is filled in for the current month and for
        ``months_ahead`` more; only the current month's has to exist.
        """
        found: list[tuple[str, bool]] = []
        for url in self.urls:
            if not is_dated(url):
                found.append((url, False))
                continue
            for offset in range(self.months_ahead + 1):
                months = today.year * 12 + today.month - 1 + offset
                found.append((dated(url, months // 12, months % 12 + 1), offset > 0))
        return found


class Venue(_Strict):
    id: str
    name: str
    city: str
    address: str | None = None
    url: str | None = None
    timezone: str | None = None
    default_duration_minutes: int | None = Field(default=None, ge=15, le=1440)
    source: Source
    filters: Filters = Field(default_factory=Filters)
    enabled: bool = True
    notes: str | None = None

    @field_validator("id")
    @classmethod
    def _slug(cls, value: str) -> str:
        if not SLUG.match(value):
            raise ValueError("id must be lowercase letters, digits and hyphens")
        return value

    @field_validator("timezone")
    @classmethod
    def _tz(cls, value: str | None) -> str | None:
        return _check_timezone(value)


class City(_Strict):
    name: str
    calendar_name: str | None = None


class Region(_Strict):
    name: str
    calendar_name: str | None = None
    cities: dict[str, City]


def check_user_agent(value: str) -> str:
    """A User-Agent header value that can be sent as it is; raises ValueError otherwise."""
    value = value.strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]+[\x20-\x7e]{0,200}", value):
        raise ValueError(
            "must start with a product name (letters, digits, - or _) and contain only printable ASCII, "
            "for example 'my-show-feeds/1.0 (+https://example.org/about)'"
        )
    return value


class Defaults(_Strict):
    timezone: str = "America/New_York"
    model: ModelTier = "haiku"
    effort: Effort = "medium"
    default_duration_minutes: int = Field(default=120, ge=15, le=1440)
    horizon_days: int = Field(default=180, ge=7, le=730)
    keep_past_days: int = Field(default=2, ge=0, le=60)
    missing_runs_before_unlisted: int = Field(default=2, ge=1, le=10)
    drop_unlisted_after_days: int = Field(default=7, ge=0, le=60)
    filters: Filters = Field(default_factory=Filters)
    user_agent: str = "show-aggregator/0.1 (calendar feed builder)"
    request_delay_seconds: float = Field(default=1.0, ge=0, le=30)
    request_timeout_seconds: float = Field(default=30.0, ge=1, le=300)
    allow_private_hosts: bool = False
    """Allow fetching from loopback and private network addresses."""
    respect_robots: bool = True
    """Skip pages a site's robots.txt disallows for this crawler."""

    @field_validator("timezone")
    @classmethod
    def _tz(cls, value: str) -> str:
        return _check_timezone(value) or value

    @field_validator("user_agent")
    @classmethod
    def _agent(cls, value: str) -> str:
        return check_user_agent(value)


class LLMSettings(_Strict):
    models: dict[ModelTier, str] = Field(default_factory=dict)
    """Override the model ID behind a tier name."""
    max_cost_usd_per_run: float | None = Field(default=2.0, ge=0)
    """Stop calling the model once a run has spent this much. ``null`` removes the cap."""
    cache_days: int = Field(default=7, ge=0, le=90)
    refusal_fallback: bool = True
    """On sonnet and opus tiers, let the API retry a declined request on a fallback model."""
    max_chars_per_call: int = Field(default=120_000, ge=5_000, le=1_000_000)

    def model_id(self, tier: str) -> str:
        return self.models.get(tier) or DEFAULT_MODELS[tier]  # type: ignore[call-overload]


class Publish(_Strict):
    type: Literal["github_pages"] = "github_pages"
    repo: str
    """Git remote of the Pages repository (SSH or HTTPS form)."""
    branch: str = "main"
    base_url: str | None = None
    """Public URL the feeds are served from, e.g. https://name.github.io/shows"""
    cname: str | None = None
    commit_name: str = "Show Aggregator"
    commit_email: str = "show-aggregator@users.noreply.github.com"

    @field_validator("base_url")
    @classmethod
    def _base(cls, value: str | None) -> str | None:
        return _check_url(value).rstrip("/") if value else None


class Spec(_Strict):
    title: str = "Shows"
    """Calendar name of the everything feed."""
    defaults: Defaults = Field(default_factory=Defaults)
    llm: LLMSettings = Field(default_factory=LLMSettings)
    publish: Publish | None = None
    regions: dict[str, Region]
    venues: list[Venue]

    @model_validator(mode="after")
    def _cross_check(self) -> "Spec":
        problems: list[str] = []
        city_region: dict[str, str] = {}
        for region_id, region in self.regions.items():
            if not SLUG.match(region_id):
                problems.append(f"region id {region_id!r} must be lowercase letters, digits and hyphens")
            for city_id in region.cities:
                if not SLUG.match(city_id):
                    problems.append(f"city id {city_id!r} must be lowercase letters, digits and hyphens")
                if city_id in city_region:
                    problems.append(f"city {city_id!r} appears in both {city_region[city_id]!r} and {region_id!r}")
                city_region[city_id] = region_id
        seen: set[str] = set()
        for venue in self.venues:
            if venue.id in seen:
                problems.append(f"duplicate venue id {venue.id!r}")
            seen.add(venue.id)
            if venue.city not in city_region:
                problems.append(f"venue {venue.id!r} names city {venue.city!r}, which no region defines")
        if problems:
            raise ValueError("; ".join(problems))
        return self

    # -- lookups ---------------------------------------------------------
    def region_of(self, city_id: str) -> str:
        for region_id, region in self.regions.items():
            if city_id in region.cities:
                return region_id
        raise KeyError(city_id)

    def city(self, city_id: str) -> City:
        return self.regions[self.region_of(city_id)].cities[city_id]

    def venue(self, venue_id: str) -> Venue:
        for venue in self.venues:
            if venue.id == venue_id:
                return venue
        raise KeyError(venue_id)

    def timezone_of(self, venue: Venue) -> ZoneInfo:
        return ZoneInfo(venue.timezone or self.defaults.timezone)

    def duration_of(self, venue: Venue) -> int:
        return venue.default_duration_minutes or self.defaults.default_duration_minutes

    def filters_of(self, venue: Venue) -> Filters:
        return self.defaults.filters.merged(venue.filters)

    def tier_of(self, venue: Venue) -> str:
        return venue.source.model or self.defaults.model

    def effort_of(self, venue: Venue) -> str:
        return venue.source.effort or self.defaults.effort

    def robots_of(self, venue: Venue) -> bool:
        if venue.source.type == "ical":
            return False
        if venue.source.respect_robots is not None:
            return venue.source.respect_robots
        return self.defaults.respect_robots


def _format_errors(exc: ValidationError) -> str:
    lines = []
    for err in exc.errors():
        where = ".".join(str(part) for part in err["loc"]) or "(top level)"
        lines.append(f"  {where}: {err['msg']}")
    return "\n".join(lines)


def parse_spec(data: object, origin: str = "spec") -> Spec:
    if not isinstance(data, dict):
        raise SpecError(f"{origin}: expected a mapping at the top level")
    try:
        return Spec.model_validate(data)
    except ValidationError as exc:
        raise SpecError(f"{origin} is invalid:\n{_format_errors(exc)}") from exc


def load_spec(path: str | Path) -> Spec:
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SpecError(f"cannot read spec file {path}: {exc.strerror or exc}") from exc
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise SpecError(f"{path} is not valid YAML: {exc}") from exc
    return parse_spec(data, origin=str(path))
