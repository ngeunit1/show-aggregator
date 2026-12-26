"""Inspect a venue's events page and work out the cheapest way to read it.

The probe tries each source type from most to least reliable, reports what it
found, and drafts a spec entry for the first one that works. It only ever
makes plain GET requests (plus one headless-browser load when asked).
"""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from urllib.parse import quote, urljoin, urlsplit
from zoneinfo import ZoneInfo

import yaml

from .clean import absolute_link, html_to_text, make_soup, page_title, script_records
from .fetch import FetchError, Fetcher, Page, same_site
from .models import RawEvent
from .sources import jsonld as jsonld_source
from .sources import squarespace as squarespace_source
from .sources import tribe as tribe_source
from .sources.ical import parse_calendar
from .sources.images import IMAGE_EXT, SKIP_HINT
from .spec import Defaults, Source, Venue
from .timeutil import UTC

DATE_HINT = re.compile(
    r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sept?|oct|nov|dec)[a-z]*\.?\s+\d{1,2}\b"
    r"|\b\d{1,2}[/.]\d{1,2}(?:[/.]\d{2,4})?\b"
    r"|\b\d{4}-\d{2}-\d{2}\b",
    re.IGNORECASE,
)
ISO_STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")
# A field whose value is a timestamp, in JSON or in JSON carried inside a string.
STAMPED_FIELD = re.compile(r'\\?"([A-Za-z_][A-Za-z0-9_]{1,40})\\?"\s*:\s*\\?"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}')
NOISE = re.compile(r"karaoke|open[ -]?mic|\btrivia\b|\bprivate (event|party)\b|^\W*closed\b|\bdummy\b", re.IGNORECASE)
DETAIL_HINT = re.compile(r"/(events?|shows?|calendar|gigs?|performances?|live-music|whats-on|tickets?)/[^/?#]+/?$", re.IGNORECASE)
PLATFORMS = {
    "WordPress": r"wp-content|wp-json",
    "The Events Calendar plugin": r"tribe-events|the-events-calendar",
    "Events Manager plugin": r"wp-events-plugin|events-manager|\bem-item\b",
    "Squarespace": r"squarespace-cdn|Static\.SQUARESPACE_CONTEXT",
    "Wix": r"static\.wixstatic\.com|wix-code",
    "Shopify": r"cdn\.shopify\.com",
    "Square Online / Weebly": r"editmysite\.com|__BOOTSTRAP_STATE__",
    "Tockify calendar": r"tockify",
    "Google Calendar embed": r"calendar\.google\.com/calendar",
    "MusicIDB calendar": r"musicidb",
    "SociableKit widget": r"sociablekit",
    "Eventbrite": r"eventbrite\.",
    "DICE": r"dice\.fm",
    "TicketWeb": r"ticketweb\.",
    "Ticketmaster": r"ticketmaster\.",
    "AXS": r"\baxs\.com",
    "Etix": r"etix\.com",
    "Tixr": r"tixr\.com",
    "SeeTickets": r"seetickets\.",
    "Bandsintown": r"bandsintown",
    "Seat Engine": r"seatengine",
}
MIN_DATES = 5
SAMPLE = 3


@dataclass
class Finding:
    kind: str
    works: bool
    summary: str
    url: str | None = None
    count: int = 0
    sample: list[str] = field(default_factory=list)
    source: dict | None = None
    """The ``source:`` block that would read this venue this way."""


@dataclass
class ProbeReport:
    url: str
    final_url: str | None = None
    title: str | None = None
    error: str | None = None
    findings: list[Finding] = field(default_factory=list)
    platforms: list[str] = field(default_factory=list)
    advice: list[str] = field(default_factory=list)
    recommended: Finding | None = None
    entry: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "venue"


_GENERIC = re.compile(r"\b(events?|calendar|upcoming|shows?|schedule|home|tickets|live music|welcome)\b", re.IGNORECASE)


def _guess_name(title: str | None, url: str) -> str:
    """The venue's name from a page title such as "Events - The Venue" or "The Venue | Live Music"."""
    host = (urlsplit(url).hostname or "venue").removeprefix("www.")
    if not title:
        return host
    parts = [part.strip() for part in re.split(r"\s+[|–—·:-]\s+", title) if part.strip()]
    named = [part for part in parts if not _GENERIC.search(part)]
    return (named[-1] if named else parts[-1]) if parts else host


def _describe(event: RawEvent) -> str:
    when = event.start.strftime("%Y-%m-%d %H:%M") if event.start else event.day.isoformat()
    return f"{when}  {event.title}"


def _sample(events: list[RawEvent]) -> list[str]:
    ordered = sorted(events, key=lambda e: (e.day, e.start.isoformat() if e.start else ""))
    return [_describe(e) for e in ordered[:SAMPLE]]


def _noise(events: list[RawEvent]) -> int:
    return sum(1 for e in events if NOISE.search(e.title))


class _Prober:
    def __init__(self, url: str, fetcher: Fetcher, tz: ZoneInfo, now: datetime, horizon_days: int) -> None:
        self.url = url
        self.fetcher = fetcher
        self.tz = tz
        self.today = now.astimezone(tz).date()
        self.horizon = self.today + timedelta(days=horizon_days)
        parts = urlsplit(url)
        self.origin = f"{parts.scheme}://{parts.netloc}"
        self.venue = Venue(id="probe", name="probe", city="probe", source=Source(type="html", url=url))
        self.report = ProbeReport(url=url)
        self.noise = 0

    def _get(self, url: str, accept: str | None = None, robots: bool = True) -> Page | None:
        try:
            return self.fetcher.get(url, accept=accept, robots=robots)
        except FetchError:
            return None

    def _upcoming(self, events: list[RawEvent]) -> list[RawEvent]:
        return [e for e in events if self.today <= e.day <= self.horizon]

    # -- individual checks -------------------------------------------------
    def tribe(self) -> Finding:
        endpoint = self.origin + tribe_source.API_PATH
        page = self._get(f"{endpoint}?per_page=10", accept="application/json")
        if page is None:
            return Finding("tribe", False, "no WordPress events API at /wp-json/tribe/events/v1/events")
        try:
            data = json.loads(page.body)
            items = data["events"]
            events = [e for item in items if (e := tribe_source.parse_event(item, self.venue, self.tz))]
        except (ValueError, KeyError, TypeError):
            return Finding("tribe", False, "the events API path answered, but not with an events list")
        total = int(data.get("total") or len(events))
        if not events:
            return Finding("tribe", False, "the WordPress events API is present but lists no upcoming events")
        self.noise = max(self.noise, _noise(events))
        return Finding("tribe", True, f"WordPress events API lists {total} upcoming events", endpoint, total, _sample(events), {"type": "tribe", "url": self.origin})

    def _ical_candidates(self, page: Page, html: str) -> list[str]:
        soup = make_soup(page.markup)
        found: list[str] = []
        for link in soup.find_all("link", attrs={"type": re.compile("text/calendar", re.I)}):
            found.append(urljoin(page.url, str(link.get("href") or "")))
        for anchor in soup.find_all("a", href=True):
            href = str(anchor["href"])
            if href.startswith("webcal:"):
                found.append("https:" + href[len("webcal:"):])
            elif re.search(r"\.ics(\?|$)|[?&]ical=1", href):
                found.append(urljoin(page.url, href))
        for match in re.finditer(r"calendar\.google\.com/calendar/(?:u/\d/)?embed\?[^\"'\s<>]*?src=([^&\"'\s<>]+)", html):
            calendar_id = match.group(1).replace("%40", "@").replace("%23", "#")
            found.append(f"https://calendar.google.com/calendar/ical/{quote(calendar_id, safe='')}/public/basic.ics")
        for match in re.finditer(r"data-tockify-calendar=[\"']([\w-]+)[\"']", html):
            found.append(f"https://tockify.com/api/feeds/ics/{match.group(1)}")
        if re.search(r"tribe-events|the-events-calendar", html):
            found.append(self.url.split("?")[0].rstrip("/") + "/?ical=1")
        if re.search(r"wp-events-plugin|events-manager|\bem-item\b", html):
            found.append(self.origin + "/events.ics")
        unique = [u for u in dict.fromkeys(found) if u.startswith(("http://", "https://"))]
        return unique[:6]

    def ical(self, page: Page, html: str) -> Finding:
        candidates = self._ical_candidates(page, html)
        if not candidates:
            return Finding("ical", False, "no calendar feed is linked or embedded on the page")
        best: Finding | None = None
        for candidate in candidates:
            feed = self._get(candidate, accept="text/calendar,*/*;q=0.5", robots=False)
            if feed is None or b"BEGIN:VCALENDAR" not in feed.body[:4096].upper():
                continue
            try:
                events = self._upcoming(parse_calendar(feed.body, self.venue, self.tz, self.today, self.horizon).events)
            except Exception:
                continue
            if events and (best is None or len(events) > best.count):
                self.noise = max(self.noise, _noise(events))
                best = Finding("ical", True, f"calendar feed with {len(events)} upcoming events", candidate, len(events), _sample(events), {"type": "ical", "url": candidate})
        return best or Finding("ical", False, f"{len(candidates)} possible feed link(s) found, but none returned upcoming events")

    def squarespace(self, page: Page, html: str) -> Finding:
        if not re.search(PLATFORMS["Squarespace"], html):
            return Finding("squarespace", False, "not a Squarespace site")
        events, entries = squarespace_source.events_in_page(page, self.venue, self.tz)
        if not entries:
            return Finding("squarespace", False, "a Squarespace site, but this page is not an events list")
        events = self._upcoming(events)
        if not events:
            return Finding("squarespace", False, "a Squarespace events list with no upcoming events")
        self.noise = max(self.noise, _noise(events))
        return Finding("squarespace", True, f"Squarespace events list with {len(events)} upcoming events", page.url, len(events), _sample(events), {"type": "squarespace", "url": self.url})

    def jsonld(self, page: Page) -> Finding:
        events = self._upcoming(jsonld_source.events_in_page(page, self.venue, self.tz))
        if events:
            self.noise = max(self.noise, _noise(events))
            return Finding("jsonld", True, f"{len(events)} upcoming schema.org events embedded in the page", page.url, len(events), _sample(events), {"type": "jsonld", "url": self.url})
        # Perhaps each event's own page carries one: sample a few detail links.
        soup = make_soup(page.markup)
        links: list[str] = []
        for anchor in soup.find_all("a", href=True):
            link = absolute_link(page.url, str(anchor["href"]))
            if link and link not in links and same_site(link, page.url) and DETAIL_HINT.search(urlsplit(link).path):
                links.append(link)
        hits = 0
        sample: list[str] = []
        for link in links[:3]:
            detail = self._get(link)
            found = jsonld_source.events_in_page(detail, self.venue, self.tz) if detail else []
            if found:
                hits += 1
                sample.extend(_sample(found)[:1])
        if hits:
            prefix = re.match(r"(.*/)[^/]+/?$", urlsplit(links[0]).path)
            pattern = re.escape(prefix.group(1)) + r"[^/]+/?$" if prefix else None
            source = {"type": "jsonld", "url": self.url, "detail_links": {"pattern": pattern, "max": 80}}
            return Finding(
                "jsonld", True,
                f"schema.org events on each event's own page ({hits} of {min(len(links), 3)} sampled; {len(links)} event links on the listing)",
                self.url, len(links), sample, source,
            )
        return Finding("jsonld", False, "no schema.org Event data on the page or on sampled event pages")

    def html_text(self, page: Page, label: str = "html") -> tuple[Finding, int]:
        text = html_to_text(page.markup, page.url)
        dates = len(DATE_HINT.findall(text))
        if dates >= MIN_DATES:
            source: dict = {"type": "html", "url": self.url}
            if page.rendered:
                source["fetch"] = "browser"
            how = "after rendering in a browser" if page.rendered else "in the plain page"
            return Finding(label, True, f"listing text is readable {how}: {dates} dates in {len(text):,} characters (needs a model)", page.url, dates, [], source), dates
        return Finding(label, False, f"only {dates} date(s) in {len(text):,} characters of page text"), dates

    def script_data(self, html: str) -> Finding:
        best_count, token = 0, None
        for script in make_soup(html).find_all("script"):
            if script.get("src") or "ld+json" in str(script.get("type") or ""):
                continue
            body = script.string or script.get_text() or ""
            count = len(ISO_STAMP.findall(body))
            if count > best_count:
                keys = re.findall(r"[\"']?([A-Za-z_]{4,20})[\"']?\s*:", body)
                common = max(set(keys), key=keys.count) if keys else None
                best_count, token = count, common
        if best_count >= MIN_DATES:
            # Records that read as JSON are the better way in: they come out the same on every
            # request, which a Next.js page's raw scripts do not.
            fields = [name for name, _ in Counter(STAMPED_FIELD.findall(html)).most_common(4)]
            counts = {name: len(script_records(html, name).splitlines()) for name in fields}
            best = max(fields, key=lambda name: (counts[name], "start" in name.lower()), default=None)
            if best and counts[best] >= MIN_DATES:
                source = {"type": "html", "url": self.url, "script_records": best}
                return Finding("script data", True, f"{counts[best]} data records with a {best} time in the page's scripts (readable with script_records; needs a model)", self.url, counts[best], [], source)
        if best_count >= MIN_DATES and token:
            source = {"type": "html", "url": self.url, "include_scripts": token}
            return Finding("script data", True, f"{best_count} timestamps in inline page data (readable with include_scripts; needs a model)", self.url, best_count, [], source)
        return Finding("script data", False, "no event data in inline scripts")

    def images(self, page: Page, dates: int) -> Finding:
        soup = make_soup(page.markup)
        big = 0
        for img in soup.find_all("img"):
            src = str(img.get("src") or img.get("data-src") or "")
            path = urlsplit(src).path
            if not src or path.lower().endswith(".svg") or SKIP_HINT.search(path.rsplit("/", 1)[-1]):
                continue
            width = str(img.get("width") or "")
            if width.isdigit() and int(width) < 300:
                continue
            if IMAGE_EXT.search(path) or img.get("srcset"):
                big += 1
        if big >= 2 and dates < MIN_DATES:
            source = {"type": "images", "url": self.url}
            return Finding("images", True, f"{big} sizeable images and almost no date text: shows may be posted as flyers (needs a vision-capable model)", page.url, big, [], source)
        return Finding("images", False, f"{big} sizeable image(s); the page does not look flyer-only")


ORDER = ["tribe", "ical", "squarespace", "jsonld", "html", "script data", "html (browser)", "images"]


def probe(
    url: str,
    *,
    name: str | None = None,
    city: str = "CITY",
    use_browser: bool = False,
    user_agent: str | None = None,
    fetcher: Fetcher | None = None,
    now: datetime | None = None,
) -> ProbeReport:
    defaults = Defaults()
    now = now or datetime.now(UTC)
    tz = ZoneInfo(defaults.timezone)
    own = fetcher is None
    fetcher = fetcher or Fetcher(user_agent=user_agent or defaults.user_agent, delay=defaults.request_delay_seconds, retries=1, browser_timezone=defaults.timezone)
    prober = _Prober(url, fetcher, tz, now, defaults.horizon_days)
    report = prober.report
    try:
        page: Page | None = None
        try:
            page = fetcher.get(url)
        except FetchError as exc:
            report.error = str(exc)
        findings: list[Finding] = [prober.tribe()]
        dates = 0
        if page is not None:
            html = page.text
            report.final_url = page.url
            report.title = page_title(page.markup)
            report.platforms = [label for label, pattern in PLATFORMS.items() if re.search(pattern, html, re.IGNORECASE)]
            findings.append(prober.ical(page, html))
            findings.append(prober.squarespace(page, html))
            findings.append(prober.jsonld(page))
            text_finding, dates = prober.html_text(page)
            findings.append(text_finding)
            findings.append(prober.script_data(html))
        if use_browser:
            try:
                rendered = fetcher.render(url)
                rendered_finding, rendered_dates = prober.html_text(rendered, "html (browser)")
                if rendered_finding.works and rendered_dates < dates + MIN_DATES and dates >= MIN_DATES:
                    rendered_finding = Finding("html (browser)", False, f"rendering adds nothing: {rendered_dates} dates against {dates} in the plain page")
                findings.append(rendered_finding)
                if page is None:
                    report.error = None
                    report.final_url = rendered.url
                    report.title = page_title(rendered.markup)
            except FetchError as exc:
                findings.append(Finding("html (browser)", False, f"browser load failed: {exc}"))
        if page is not None:
            findings.append(prober.images(page, dates))
    finally:
        if own:
            fetcher.close()

    report.findings = findings
    working = sorted((f for f in findings if f.works), key=lambda f: ORDER.index(f.kind))
    report.recommended = working[0] if working else None
    structured = report.recommended is not None and report.recommended.kind in ("tribe", "ical", "squarespace", "jsonld")
    if not use_browser and page is not None and dates < MIN_DATES and not structured:
        report.advice.append("The plain page has little date text. Re-run with --browser to see whether the list is drawn by JavaScript.")
    if prober.noise:
        report.advice.append(f"{prober.noise} sampled listing(s) look like karaoke, trivia, open-mic, closed or private entries; the default filters drop these.")
    if report.recommended and report.recommended.kind in ("html", "script data", "html (browser)", "images"):
        report.advice.append("This venue needs a model. Start on the default tier and raise it only if `shows preview` and a test run show misses.")
    if report.recommended and report.recommended.source:
        label = name or _guess_name(report.title, url)
        entry = {"id": _slug(label), "name": label, "city": city, "url": prober.origin, "source": report.recommended.source}
        report.entry = yaml.safe_dump([entry], sort_keys=False, allow_unicode=True, width=100)
    return report


def format_report(report: ProbeReport) -> str:
    lines = [f"Probe of {report.url}"]
    if report.title:
        lines.append(f"Page title: {report.title}")
    if report.error:
        lines.append(f"Could not fetch the page: {report.error}")
    if report.platforms:
        lines.append(f"Seen in the page: {', '.join(report.platforms)}")
    lines.append("")
    for finding in report.findings:
        mark = "yes" if finding.works else "no "
        lines.append(f"  [{mark}] {finding.kind:<15} {finding.summary}")
        if finding.works and finding.url and finding.url != report.url:
            lines.append(f"        {finding.url}")
        for sample in finding.sample:
            lines.append(f"          {sample}")
    lines.append("")
    if report.recommended is None:
        lines.append("No way of reading this page was found.")
    else:
        lines.append(f"Recommended: {report.recommended.kind}. Draft spec entry (set the city and add an address):")
        lines.append("")
        lines.extend("  " + row for row in (report.entry or "").rstrip().splitlines())
    for note in report.advice:
        lines.append("")
        lines.append(f"Note: {note}")
    return "\n".join(lines)
