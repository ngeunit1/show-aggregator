"""The sources that need no model: tribe, ical, jsonld, squarespace."""

import datetime as dt
import json
from zoneinfo import ZoneInfo

import pytest

from show_aggregator import sources
from show_aggregator.sources import RunContext, SourceError
from show_aggregator.sources.ical import parse_calendar
from show_aggregator.timeutil import UTC

from conftest import NOW, make_spec, venue

NY = ZoneInfo("America/New_York")


def collect(spec, site, venue_id=None):
    target = spec.venue(venue_id) if venue_id else spec.venues[0]
    with site.fetcher() as fetcher:
        return sources.collect(target, RunContext(spec=spec, fetcher=fetcher, now=NOW))


# -- tribe ---------------------------------------------------------------

def tribe_event(id, title, start, **extra):
    return {"id": id, "title": title, "start_date": start, "end_date": start, "timezone": "UTC", "url": f"https://club.example/event/{id}/", **extra}


def test_tribe_reads_the_api_and_follows_its_pages(site):
    first = {"events": [tribe_event(1, "Band &amp; Friends", "2027-01-09 20:00:00", cost="$15", categories=[{"name": "Music"}])], "next_rest_url": "https://club.example/wp-json/tribe/events/v1/events?page=2"}
    second = {"events": [tribe_event(2, "Late Show", "2027-01-10 22:30:00", website="https://tickets.example/2")]}

    def api(request):
        import httpx

        return httpx.Response(200, json=second if request.url.params.get("page") == "2" else first)

    site.handle("https://club.example/wp-json/tribe/events/v1/events", api)
    result = collect(make_spec(), site)
    assert [e.title for e in result.events] == ["Band & Friends", "Late Show"]
    band = result.events[0]
    # The site's own (often wrong) timezone label is ignored: times are venue-local wall-clock.
    assert band.start == dt.datetime(2027, 1, 9, 20, 0, tzinfo=NY)
    assert (band.source_id, band.price, band.categories) == ("1", "$15", ["Music"])
    assert result.events[1].ticket_url == "https://tickets.example/2"
    assert result.pages == 2


def test_tribe_does_not_follow_a_next_link_to_another_site(site):
    body = {"events": [tribe_event(1, "Band", "2027-01-09 20:00:00")], "next_rest_url": "https://evil.example/wp-json/tribe/events/v1/events?page=2"}
    site.add("https://club.example/wp-json/tribe/events/v1/events", json.dumps(body), content_type="application/json")
    result = collect(make_spec(), site)
    assert len(result.events) == 1
    assert not any("evil.example" in url for url in site.urls())


def test_tribe_rejects_a_page_that_is_not_the_api(site):
    site.add("https://club.example/wp-json/tribe/events/v1/events", "<html>nope</html>")
    with pytest.raises(SourceError):
        collect(make_spec(), site)


# -- ical ----------------------------------------------------------------

ICS = """BEGIN:VCALENDAR
VERSION:2.0
PRODID:-//venue//EN
BEGIN:VEVENT
UID:one@venue
DTSTART;TZID=America/New_York:20270109T200000
DTEND;TZID=America/New_York:20270109T230000
SUMMARY:Timed Show
CATEGORIES:Music,Jazz
URL:https://hall.example/one
END:VEVENT
BEGIN:VEVENT
UID:float@venue
DTSTART:20270110T193000
SUMMARY:Floating Time Show
END:VEVENT
BEGIN:VEVENT
UID:utc@venue
DTSTART:20270111T010000Z
SUMMARY:UTC Show
END:VEVENT
BEGIN:VEVENT
UID:fest@venue
DTSTART;VALUE=DATE:20270115
DTEND;VALUE=DATE:20270118
SUMMARY:Three Day Festival
END:VEVENT
BEGIN:VEVENT
UID:weekly@venue
DTSTART;TZID=America/New_York:20270104T190000
RRULE:FREQ=WEEKLY;COUNT=3
SUMMARY:Monday Session
END:VEVENT
BEGIN:VEVENT
UID:old@venue
DTSTART;TZID=America/New_York:20260101T200000
SUMMARY:Long Past
END:VEVENT
END:VCALENDAR
""".replace("\n", "\r\n").encode()


def parse_all(body=ICS):
    spec = make_spec(venue(type="ical", url="https://hall.example/cal.ics"))
    return parse_calendar(body, spec.venues[0], NY, dt.date(2026, 12, 22), dt.date(2027, 6, 1))


def parse(body=ICS, notes=None):
    parsed = parse_all(body)
    if notes is not None:
        notes.extend(parsed.notes)
    return parsed.events


def test_ical_times_zones_and_all_day_events():
    events = {e.title: e for e in parse() if e.title != "Monday Session"}
    assert set(events) == {"Timed Show", "Floating Time Show", "UTC Show", "Three Day Festival"}
    timed = events["Timed Show"]
    assert timed.start.astimezone(UTC) == dt.datetime(2027, 1, 10, 1, 0, tzinfo=UTC)
    assert timed.end - timed.start == dt.timedelta(hours=3)
    assert (timed.source_id, timed.url, timed.categories) == ("one@venue", "https://hall.example/one", ["Music", "Jazz"])
    # A time with no zone is the venue's local time.
    assert events["Floating Time Show"].start == dt.datetime(2027, 1, 10, 19, 30, tzinfo=NY)
    # A UTC instant late in the evening belongs to the previous local day.
    assert events["UTC Show"].day == dt.date(2027, 1, 10)
    fest = events["Three Day Festival"]
    assert fest.all_day and fest.day == dt.date(2027, 1, 15) and fest.end_day == dt.date(2027, 1, 17)  # DTEND is exclusive


def test_ical_recurring_events_expand_with_distinct_ids():
    sessions = [e for e in parse() if e.title == "Monday Session"]
    assert [e.day for e in sessions] == [dt.date(2027, 1, 4), dt.date(2027, 1, 11), dt.date(2027, 1, 18)]
    assert len({e.source_id for e in sessions}) == 3
    assert all(e.source_id.startswith("weekly@venue#") for e in sessions)


def test_ical_tolerates_malformed_calendar_properties_and_alarms():
    body = ICS.replace(b"PRODID:-//venue//EN\r\n", b"PRODID:-//venue//EN\r\nREFRESH-INTERVAL:P15M\r\nX-PUBLISHED-TTL:P15M\r\n")
    body = body.replace(b"SUMMARY:Timed Show\r\n", b"SUMMARY:Timed Show\r\nBEGIN:VALARM\r\nTRIGGER:garbage\r\nACTION:DISPLAY\r\nEND:VALARM\r\n")
    assert len(parse(body)) == len(parse())


def test_ical_skips_an_event_that_cannot_be_parsed_and_says_so():
    broken = b"BEGIN:VEVENT\r\nUID:bad@venue\r\nDTSTART:not-a-date\r\nSUMMARY:Broken\r\nEND:VEVENT\r\n"
    body = ICS.replace(b"BEGIN:VEVENT\r\nUID:one@venue", broken + b"BEGIN:VEVENT\r\nUID:one@venue")
    notes: list[str] = []
    events = parse(body, notes)
    assert "Broken" not in {e.title for e in events} and len(events) == len(parse())
    assert notes and "skipped" in notes[0]


def test_ical_rejects_something_that_is_not_a_calendar():
    with pytest.raises(SourceError):
        parse(b"<html>Sign in</html>")


def test_ical_feed_is_fetched_even_when_robots_disallows_it(site):
    site.add("https://hall.example/robots.txt", "User-agent: *\nDisallow: /\n", content_type="text/plain")
    site.add("https://hall.example/cal.ics", ICS, content_type="text/calendar")
    spec = make_spec(venue(type="ical", url="https://hall.example/cal.ics"))
    assert len(collect(spec, site).events) == 7


# -- jsonld --------------------------------------------------------------

def page_with(*blocks):
    scripts = "".join(f'<script type="application/ld+json">{json.dumps(b)}</script>' for b in blocks)
    return f"<html><body>{scripts}<a href='/shows/band'>Band</a><a href='/shows/other'>Other</a><a href='/about'>About</a></body></html>"


def music_event(name, start, **extra):
    return {"@context": "https://schema.org", "@type": "MusicEvent", "name": name, "startDate": start, **extra}


def test_jsonld_reads_events_wherever_they_are_nested(site):
    venue_block = {"@type": "EventVenue", "name": "Club", "events": [music_event("Nested &#038; Show", "2027-01-09T20:00:00-05:00")]}
    graph = {"@graph": [music_event("Graph Show", "2027-01-10T19:00:00", doorTime="18:00", offers={"price": "25", "priceCurrency": "USD", "url": "https://tix.example/g", "availability": "https://schema.org/SoldOut"}, eventStatus="https://schema.org/EventScheduled")]}
    broken = "{not json"
    html = page_with(venue_block, graph).replace("</body>", f'<script type="application/ld+json">{broken}</script></body>')
    site.add("https://club.example/", html)
    spec = make_spec(venue(type="jsonld", url="https://club.example/"))
    events = {e.title: e for e in collect(spec, site).events}
    assert set(events) == {"Nested & Show", "Graph Show"}
    show = events["Graph Show"]
    assert show.start == dt.datetime(2027, 1, 10, 19, 0, tzinfo=NY)
    assert show.doors == dt.datetime(2027, 1, 10, 18, 0, tzinfo=NY)
    assert (show.price, show.ticket_url, show.status) == ("$25", "https://tix.example/g", "sold_out")


def test_jsonld_marks_cancelled_events_and_ignores_non_events(site):
    cancelled = music_event("Off", "2027-02-01T20:00:00", eventStatus="https://schema.org/EventCancelled")
    organization = {"@type": "Organization", "name": "Club", "startDate": "2027-01-01"}
    site.add("https://club.example/", page_with(cancelled, organization))
    spec = make_spec(venue(type="jsonld", url="https://club.example/"))
    events = collect(spec, site).events
    assert [(e.title, e.status) for e in events] == [("Off", "cancelled")]


def test_jsonld_follows_detail_links_on_the_same_site_only(site):
    listing = "<html><body><a href='/shows/band'>Band</a><a href='https://evil.example/shows/x'>X</a><a href='/about'>About</a></body></html>"
    site.add("https://club.example/shows", listing)
    site.add("https://club.example/shows/band", page_with(music_event("Band", "2027-01-09T20:00:00")))
    spec = make_spec(venue(type="jsonld", url="https://club.example/shows", source={"detail_links": {"pattern": "/shows/[^/]+$"}}))
    result = collect(spec, site)
    assert [e.title for e in result.events] == ["Band"]
    assert not any("evil.example" in url for url in site.urls())


def test_jsonld_assume_local_time_drops_a_wrong_offset(site):
    site.add("https://club.example/", page_with(music_event("Mislabelled", "2027-01-09T20:00:00+00:00")))
    plain = make_spec(venue(type="jsonld", url="https://club.example/"))
    fixed = make_spec(venue(type="jsonld", url="https://club.example/", source={"assume_local_time": True}))
    assert collect(plain, site).events[0].start.astimezone(NY).hour == 15
    assert collect(fixed, site).events[0].start.astimezone(NY).hour == 20


# -- squarespace ---------------------------------------------------------

def squarespace_article(title, day, start, end, item_id, past=False, place="Club"):
    state = "past" if past else "upcoming"
    return f"""
    <article class="eventlist-event eventlist-event--{state}">
      <a href="/events/{item_id}" class="eventlist-column-thumbnail"><img data-src="https://img.example/{item_id}.jpg" class="eventlist-thumbnail"></a>
      <div class="eventlist-datetag-time"><span class="event-time-12hr">x</span><span class="event-time-24hr">{start}</span></div>
      <div class="eventlist-cats"><a href="?category=Jazz">Jazz</a></div>
      <h1 class="eventlist-title"><a href="/events/{item_id}" class="eventlist-title-link">{title}</a></h1>
      <ul class="eventlist-meta">
        <li><time class="event-date" datetime="{day}">A day</time></li>
        <li><span class="event-time-12hr"><time class="event-time-12hr-start" datetime="{day}">x PM</time><time class="event-time-12hr-end" datetime="{day}">y PM</time></span>
            <span class="event-time-24hr"><time class="event-time-24hr-start" datetime="{day}">{start}</time><time class="event-time-12hr-end" datetime="{day}">{end}</time></span></li>
        <li class="eventlist-meta-address">{place} <a href="http://maps.example">(map)</a></li>
      </ul>
      <div class="eventlist-excerpt"><p>$15 / doors at 7</p></div>
      <span class="sqs-simple-like" data-item-id="{item_id}"></span>
    </article>"""


def test_squarespace_reads_the_public_event_list(site):
    html = "<html><body>" + squarespace_article("Quartet", "2027-01-09", "19:00", "21:30", "abc123") + squarespace_article("Late Set", "2027-01-09", "22:30", "00:30", "def456", place="Back Room") + squarespace_article("Old Show", "2026-11-01", "19:00", "21:00", "old", past=True) + "</body></html>"
    site.add("https://club.example/robots.txt", "User-agent: *\nDisallow: /*?format=json\n", content_type="text/plain")
    site.add("https://club.example/events", html)
    spec = make_spec(venue(type="squarespace", url="https://club.example/events", name="Club"))
    events = collect(spec, site).events
    assert [e.title for e in events] == ["Quartet", "Late Set"]
    quartet, late = events
    assert quartet.start == dt.datetime(2027, 1, 9, 19, 0, tzinfo=NY) and quartet.end == dt.datetime(2027, 1, 9, 21, 30, tzinfo=NY)
    assert (quartet.source_id, quartet.url, quartet.categories, quartet.room) == ("abc123", "https://club.example/events/abc123", ["Jazz"], None)
    assert quartet.description == "$15 / doors at 7"
    assert late.end == dt.datetime(2027, 1, 10, 0, 30, tzinfo=NY)  # past midnight
    assert late.room == "Back Room"
    assert all("format=json" not in url for url in site.urls())


def test_squarespace_page_without_an_event_list_is_an_error(site):
    site.add("https://club.example/events", "<html><body><p>Coming soon</p></body></html>")
    spec = make_spec(venue(type="squarespace", url="https://club.example/events"))
    with pytest.raises(SourceError, match="no Squarespace event list"):
        collect(spec, site)


# -- fixes from review ---------------------------------------------------

def with_events(*blocks: str) -> bytes:
    extra = "".join("BEGIN:VEVENT\r\n" + block.replace("\n", "\r\n") + "\r\nEND:VEVENT\r\n" for block in blocks)
    return ICS.replace(b"END:VCALENDAR", extra.encode() + b"END:VCALENDAR")


def test_tribe_says_how_far_its_answer_reaches(site):
    page = {"events": [tribe_event(1, "Band", "2027-01-09 20:00:00")]}
    site.add("https://club.example/wp-json/tribe/events/v1/events", json.dumps(page), content_type="application/json")
    spec = make_spec(venue(type="tribe", url="https://club.example"))
    result = collect(spec, site)
    # The API was asked for the whole look-ahead, so a show missing anywhere in it is really gone.
    assert result.covered_until == dt.date(2026, 12, 22) + dt.timedelta(days=spec.defaults.horizon_days) and not result.partial


def test_tribe_marks_the_read_partial_when_it_cannot_follow_every_page(site):
    page = {"events": [tribe_event(1, "Band", "2027-01-09 20:00:00")], "next_rest_url": "https://elsewhere.example/wp-json/tribe/events/v1/events?page=2"}
    site.add("https://club.example/wp-json/tribe/events/v1/events", json.dumps(page), content_type="application/json")
    result = collect(make_spec(venue(type="tribe", url="https://club.example")), site)
    assert result.partial and result.covered_until is None and len(result.events) == 1


def test_ical_separate_events_that_reuse_one_uid_are_all_kept():
    body = with_events(
        "UID:same@venue\nDTSTART;TZID=America/New_York:20270112T190000\nSUMMARY:Early Set",
        "UID:same@venue\nDTSTART;TZID=America/New_York:20270112T213000\nSUMMARY:Late Set",
        "UID:same@venue\nDTSTART;TZID=America/New_York:20270113T190000\nSUMMARY:Second Night",
    )
    events = {e.title: e for e in parse(body)}
    assert {"Early Set", "Late Set", "Second Night"} <= set(events)
    assert len({events[t].source_id for t in ("Early Set", "Late Set", "Second Night")}) == 3
    assert events["Late Set"].start == dt.datetime(2027, 1, 12, 21, 30, tzinfo=NY)


def test_ical_an_end_before_the_start_is_dropped_not_swapped():
    body = with_events("UID:odd@venue\nDTSTART;TZID=America/New_York:20270112T200000\nDTEND;TZID=America/New_York:20270112T180000\nSUMMARY:Backwards")
    event = next(e for e in parse(body) if e.title == "Backwards")
    assert event.start == dt.datetime(2027, 1, 12, 20, 0, tzinfo=NY) and event.end is None


def test_ical_rules_that_repeat_within_a_day_are_skipped_and_reported():
    body = with_events("UID:tick@venue\nDTSTART;TZID=America/New_York:20270101T000000\nRRULE:FREQ=SECONDLY\nSUMMARY:Tick", "UID:tock@venue\nDTSTART;TZID=America/New_York:20270101T000000\nRRULE:FREQ=DAILY;BYMINUTE=0,10,20,30,40\nSUMMARY:Tock")
    notes: list[str] = []
    events = parse(body, notes)
    assert len(events) == len(parse()) and not {"Tick", "Tock"} & {e.title for e in events}
    assert any("2 repeating event(s) were skipped: they repeat more often than a show schedule would" in note for note in notes)


def test_ical_expansion_is_capped(monkeypatch):
    from show_aggregator.sources import ical

    monkeypatch.setattr(ical, "MAX_OCCURRENCES", 5)
    with pytest.raises(SourceError, match="more than 5 events"):
        parse()


def test_ical_status_is_passed_on_only_when_stated():
    body = with_events(
        "UID:c@venue\nDTSTART;TZID=America/New_York:20270112T200000\nSTATUS:CANCELLED\nSUMMARY:Called Off",
        "UID:k@venue\nDTSTART;TZID=America/New_York:20270113T200000\nSTATUS:CONFIRMED\nSUMMARY:SOLD OUT: Going Ahead",
    )
    status = {e.title: e.status for e in parse(body)}
    # CONFIRMED says the entry is firm, not that the night is unaffected: the title may still say sold out.
    assert status["Called Off"] == "cancelled" and status["SOLD OUT: Going Ahead"] is None and status["Timed Show"] is None


def test_jsonld_one_malformed_event_does_not_cost_the_others(site):
    # A start at the very edge of the calendar overflows when moved into the venue's zone.
    site.add("https://club.example/shows", page_with([music_event("Edge Of Time", "0001-01-01T00:00:00+14:00"), music_event("Good Show", "2027-01-09T20:00:00-05:00"), {"@type": "MusicEvent", "name": "No Offers", "startDate": "2027-01-10T20:00:00-05:00", "offers": 7}]))
    spec = make_spec(venue(type="jsonld", url="https://club.example/shows"))
    events = collect(spec, site).events
    assert [e.title for e in events] == ["Good Show", "No Offers"]
    assert events[0].status is None  # the page stated no status


def test_jsonld_a_detail_page_that_fails_makes_the_read_partial(site):
    listing = "<html><body><a href='/event/1'>One</a><a href='/event/2'>Two</a></body></html>"
    site.add("https://club.example/shows", listing)
    site.add("https://club.example/event/1", page_with(music_event("One", "2027-01-09T20:00:00-05:00")))
    site.add("https://club.example/event/2", "gone", status=410)
    spec = make_spec(venue(type="jsonld", url="https://club.example/shows", source={"detail_links": {"selector": "a"}}))
    result = collect(spec, site)
    assert [e.title for e in result.events] == ["One"] and result.partial


def test_squarespace_reads_twelve_hour_times_when_that_is_all_the_template_has(site):
    article = """
    <article class="eventlist-event eventlist-event--upcoming">
      <h1 class="eventlist-title"><a href="/events/a1" class="eventlist-title-link">Trio</a></h1>
      <ul class="eventlist-meta">
        <li><time class="event-date" datetime="2027-01-09">Saturday</time></li>
        <li><span class="event-time-localized"><time class="event-time-localized-start">7:00 PM</time><time class="event-time-localized-end">9:30 PM</time></span></li>
      </ul>
    </article>"""
    site.add("https://club.example/events", f"<html><body>{article}</body></html>")
    spec = make_spec(venue(type="squarespace", url="https://club.example/events"))
    (trio,) = collect(spec, site).events
    assert trio.start == dt.datetime(2027, 1, 9, 19, 0, tzinfo=NY) and trio.end == dt.datetime(2027, 1, 9, 21, 30, tzinfo=NY)


# -- second review round ---------------------------------------------------------

def bare_calendar(*blocks: str) -> bytes:
    events = "".join("BEGIN:VEVENT\r\n" + block.replace("\n", "\r\n") + "\r\nEND:VEVENT\r\n" for block in blocks)
    return ("BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//venue//EN\r\n" + events + "END:VCALENDAR\r\n").encode()


UPCOMING_ONLY = (
    "UID:a@venue\nDTSTART;TZID=America/New_York:20270108T200000\nSUMMARY:Alpha",
    "UID:b@venue\nDTSTART;TZID=America/New_York:20270115T200000\nSUMMARY:Bravo",
    "UID:c@venue\nDTSTART;TZID=America/New_York:20270220T200000\nSUMMARY:Charlie",
)
LAST_YEAR = "UID:old@venue\nDTSTART;TZID=America/New_York:20260301T200000\nSUMMARY:Long Ago"


def ical_venue(**source):
    return make_spec(venue("hall", type="ical", url="https://hall.example/cal.ics", source=source))


def test_ical_a_whole_calendar_covers_the_look_ahead_and_a_feed_of_upcoming_events_may_not(site):
    horizon = dt.date(2026, 12, 22) + dt.timedelta(days=ical_venue().defaults.horizon_days)
    site.add("https://hall.example/cal.ics", bare_calendar(*UPCOMING_ONLY, LAST_YEAR), content_type="text/calendar")
    assert collect(ical_venue(), site).covered_until == horizon  # it holds last year's shows too: this is the whole calendar
    site.add("https://hall.example/cal.ics", bare_calendar(*UPCOMING_ONLY), content_type="text/calendar")
    assert collect(ical_venue(), site).covered_until is None  # could be an export of "the next N events"
    assert collect(ical_venue(complete_feed=True), site).covered_until == horizon  # unless the venue's entry says otherwise
    site.add("https://hall.example/cal.ics", bare_calendar(*UPCOMING_ONLY, LAST_YEAR), content_type="text/calendar")
    assert collect(ical_venue(complete_feed=False), site).covered_until is None
    far = "UID:far@venue\nDTSTART;TZID=America/New_York:20271105T200000\nSUMMARY:Next Autumn"
    site.add("https://hall.example/cal.ics", bare_calendar(*UPCOMING_ONLY, far), content_type="text/calendar")
    assert collect(ical_venue(), site).covered_until == horizon  # reaches past the look-ahead: nothing inside it was cut


def test_ical_the_last_show_in_a_whole_calendar_is_reported_when_it_is_deleted(site, tmp_path):
    from show_aggregator.pipeline import crawl

    spec = ical_venue()

    def run(step):
        with site.fetcher() as fetcher:
            states, report = crawl(spec, tmp_path, NOW + step * dt.timedelta(days=1), fetcher=fetcher, use_llm=False)
        return states["hall"], report.venues[0]

    site.add("https://hall.example/cal.ics", bare_calendar(*UPCOMING_ONLY, LAST_YEAR), content_type="text/calendar")
    run(0)
    site.add("https://hall.example/cal.ics", bare_calendar(*UPCOMING_ONLY[:2], LAST_YEAR), content_type="text/calendar")
    run(1)
    state, report = run(2)
    charlie = next(e for e in state.events.values() if e.title == "Charlie")
    assert report.unlisted == 1 and not charlie.listed  # it was the furthest-off show, so no later one "covered" it


def test_ical_ordinary_rules_that_name_the_minute_or_two_sets_a_night_are_kept():
    body = bare_calendar(
        "UID:weekly@venue\nDTSTART;TZID=America/New_York:20270105T200000\nRRULE:FREQ=WEEKLY;COUNT=3;BYDAY=TU;BYHOUR=20;BYMINUTE=0;BYSECOND=0\nSUMMARY:Open Mic",
        "UID:sets@venue\nDTSTART;TZID=America/New_York:20270108T190000\nRRULE:FREQ=WEEKLY;COUNT=4;BYDAY=FR;BYHOUR=19,21;BYMINUTE=0\nSUMMARY:House Band",
    )
    parsed = parse_all(body)
    assert parsed.notes == [] and parsed.unread == []
    assert [e.start.day for e in parsed.events if e.title == "Open Mic"] == [5, 12, 19]
    sets = [(e.start.day, e.start.hour) for e in parsed.events if e.title == "House Band"]
    assert sets == [(8, 19), (8, 21), (15, 19), (15, 21)]
    assert len({e.source_id for e in parsed.events}) == 3 + 2  # one identity per night for a series


def test_ical_a_feed_with_too_many_repeating_events_is_refused(monkeypatch):
    from show_aggregator.sources import ical

    monkeypatch.setattr(ical, "MAX_SERIES", 3)
    daily = [f"UID:d{i}@venue\nDTSTART;TZID=America/New_York:20270105T200000\nRRULE:FREQ=DAILY\nSUMMARY:Daily {i}" for i in range(4)]
    with pytest.raises(SourceError, match="more than 3 repeating events"):
        parse_all(bare_calendar(*daily))


def test_ical_events_with_the_same_start_and_no_id_of_their_own_are_all_kept():
    blocks = [
        "UID:event@club\nDTSTART;TZID=America/New_York:20270112T200000\nSUMMARY:Band A (Main Room)",
        "UID:event@club\nDTSTART;TZID=America/New_York:20270112T200000\nSUMMARY:Comedy B (Upstairs)",
        "UID:event@club\nDTSTART;TZID=America/New_York:20270113T200000\nSUMMARY:Band C",
    ]
    events = {e.title: e.source_id for e in parse(bare_calendar(*blocks))}
    assert set(events) == {"Band A (Main Room)", "Comedy B (Upstairs)", "Band C"} and len(set(events.values())) == 3
    assert events["Band C"] == "event@club#2027-01-13T20:00:00-05:00"
    assert {e.title: e.source_id for e in parse(bare_calendar(*reversed(blocks)))} == events  # whatever the order in the file

    for uid_line in ("", "UID:\n"):
        body = bare_calendar(
            f"{uid_line}DTSTART;TZID=America/New_York:20270112T200000\nSUMMARY:Band A",
            f"{uid_line}DTSTART;TZID=America/New_York:20270112T200000\nSUMMARY:Comedy B",
            f"{uid_line}DTSTART;TZID=America/New_York:20270113T200000\nSUMMARY:Band C",
        )
        found = parse(body)
        assert sorted(e.title for e in found) == ["Band A", "Band C", "Comedy B"]
        assert all(e.source_id is None for e in found)  # a made-up id is never used as an identity


def test_ical_start_and_end_of_different_kinds_never_move_the_start():
    body = bare_calendar(
        "UID:1@v\nDTSTART;TZID=America/New_York:20270105T200000\nDTEND:20270105T180000\nSUMMARY:Floating End Before Start",
        "UID:2@v\nDTSTART:20270106T200000\nDTEND:20270107T040000Z\nSUMMARY:Floating Start Zoned End",
        "UID:3@v\nDTSTART;VALUE=DATE:20270107\nDTEND:20270107T230000\nSUMMARY:Date Start Timed End",
        "UID:4@v\nDTSTART:20270108T200000\nDURATION:-PT2H\nSUMMARY:Negative Length",
        "UID:5@v\nDTSTART;TZID=America/New_York:20270109T200000\nDTEND:20270109T230000\nSUMMARY:Floating End After Start",
    )
    events = {e.title: e for e in parse(body)}
    assert len(events) == 5
    at = lambda day, hour: dt.datetime(2027, 1, day, hour, 0, tzinfo=NY)  # noqa: E731
    assert (events["Floating End Before Start"].start, events["Floating End Before Start"].end) == (at(5, 20), None)
    # A time with no zone is the venue's wall clock: 8pm stays 8pm, and the end (04:00 UTC) is 11pm that night.
    assert (events["Floating Start Zoned End"].start, events["Floating Start Zoned End"].end) == (at(6, 20), at(6, 23))
    whole_day = events["Date Start Timed End"]
    assert whole_day.all_day and whole_day.day == dt.date(2027, 1, 7) and whole_day.start is None
    assert (events["Negative Length"].start, events["Negative Length"].end) == (at(8, 20), None)
    assert (events["Floating End After Start"].start, events["Floating End After Start"].end) == (at(9, 20), at(9, 23))


def test_ical_an_event_with_its_start_given_twice_costs_only_itself(site):
    twice = "UID:twice@venue\nDTSTART;TZID=America/New_York:20270112T200000\nDTSTART;TZID=America/New_York:20270113T200000\nSUMMARY:Stated Twice"
    no_id = "DTSTART;TZID=America/New_York:20270114T200000\nDTEND;TZID=America/New_York:20270114T210000\nDTEND;TZID=America/New_York:20270114T220000\nSUMMARY:Two Ends No Id"
    parsed = parse_all(bare_calendar(*UPCOMING_ONLY, twice))
    assert [e.title for e in parsed.events] == ["Alpha", "Bravo", "Charlie"] and parsed.unread == ["twice@venue"]
    assert any("1 event(s) in the feed could not be read" in note for note in parsed.notes)
    site.add("https://hall.example/cal.ics", bare_calendar(*UPCOMING_ONLY, LAST_YEAR, twice), content_type="text/calendar")
    result = collect(ical_venue(), site)
    assert result.unread_ids == ["twice@venue"] and not result.partial  # the store is told which show not to count as gone
    site.add("https://hall.example/cal.ics", bare_calendar(*UPCOMING_ONLY, LAST_YEAR, no_id), content_type="text/calendar")
    assert collect(ical_venue(), site).partial  # with no id to name, nothing in this read is counted as missing


def test_squarespace_reads_the_end_time_of_an_event_that_ends_the_next_day(site):
    article = """
    <article class="eventlist-event eventlist-event--upcoming">
      <h1 class="eventlist-title"><a href="/events/late" class="eventlist-title-link">Club Night</a></h1>
      <ul class="eventlist-meta">
        <li class="eventlist-meta-date"><time class="event-date" datetime="2027-01-09">Saturday, January 9, 2027</time>
            <span class="event-time-12hr"><time class="event-time-12hr">10:00 PM</time></span>
            <span class="event-time-24hr"><time class="event-time-24hr">22:00</time></span></li>
        <li class="eventlist-meta-date"><time class="event-date" datetime="2027-01-10">Sunday, January 10, 2027</time>
            <span class="event-time-12hr"><time class="event-time-12hr">2:00 AM</time></span>
            <span class="event-time-24hr"><time class="event-time-24hr">02:00</time></span></li>
      </ul>
      <span class="sqs-simple-like" data-item-id="late"></span>
    </article>"""
    site.add("https://club.example/events", f"<html><body>{article}</body></html>")
    event = collect(make_spec(venue(type="squarespace", url="https://club.example/events", name="Club")), site).events[0]
    assert event.start == dt.datetime(2027, 1, 9, 22, 0, tzinfo=NY) and event.end == dt.datetime(2027, 1, 10, 2, 0, tzinfo=NY)


def test_squarespace_the_same_time_shown_twice_is_not_an_end_time(site):
    article = """
    <article class="eventlist-event eventlist-event--upcoming">
      <h1 class="eventlist-title"><a href="/events/one" class="eventlist-title-link">One Time Only</a></h1>
      <ul class="eventlist-meta">
        <li><time class="event-date" datetime="2027-01-09">Saturday</time>
            <span class="event-time-24hr">20:00</span> <span class="event-time-24hr">20:00</span></li>
      </ul>
    </article>"""
    site.add("https://club.example/events", f"<html><body>{article}</body></html>")
    event = collect(make_spec(venue(type="squarespace", url="https://club.example/events", name="Club")), site).events[0]
    assert event.start == dt.datetime(2027, 1, 9, 20, 0, tzinfo=NY) and event.end is None  # not a show lasting a whole day


def test_tribe_an_unset_date_is_skipped_wherever_the_venue_is(site, tmp_path):
    from show_aggregator.pipeline import crawl

    page = {"events": [tribe_event(1, "Placeholder", "0001-01-01 00:00:00"), tribe_event(2, "Nothing Set", "0000-00-00 00:00:00"), tribe_event(3, "Real Show", "2027-01-09 20:00:00")]}
    site.add("https://club.example/wp-json/tribe/events/v1/events", json.dumps(page), content_type="application/json")
    spec = make_spec(venue(type="tribe", url="https://club.example", timezone="Europe/Berlin"))
    with site.fetcher() as fetcher:
        states, report = crawl(spec, tmp_path, NOW, fetcher=fetcher, use_llm=False)
    assert report.venues[0].status == "ok" and [e.title for e in states["club"].events.values()] == ["Real Show"]


def test_a_status_banner_in_the_title_counts_when_the_source_only_says_the_event_is_on(site, tmp_path):
    from show_aggregator.pipeline import crawl

    events = [
        music_event("SOLD OUT: Big Night", "2027-01-09T20:00:00-05:00", eventStatus="https://schema.org/EventScheduled"),
        music_event("POSTPONED - Spring Gala", "2027-01-10T20:00:00-05:00", eventStatus="EventScheduled"),
        music_event("Quiet Night", "2027-01-11T20:00:00-05:00", eventStatus="https://schema.org/EventScheduled"),
        music_event("Called Off", "2027-01-12T20:00:00-05:00", eventStatus="https://schema.org/EventCancelled"),
    ]
    site.add("https://club.example/shows", page_with(*events))
    site.add("https://club.example/cal.ics", bare_calendar("UID:k@v\nDTSTART;TZID=America/New_York:20270113T200000\nSTATUS:CONFIRMED\nSUMMARY:Late Show (sold out)"), content_type="text/calendar")
    spec = make_spec(venue("club", type="jsonld", url="https://club.example/shows"), venue("feed", type="ical", url="https://club.example/cal.ics"))
    with site.fetcher() as fetcher:
        states, _ = crawl(spec, tmp_path, NOW, fetcher=fetcher, use_llm=False)
    status = {e.title: e.status for state in states.values() for e in state.events.values()}
    assert status == {"SOLD OUT: Big Night": "sold_out", "POSTPONED - Spring Gala": "postponed", "Quiet Night": "scheduled", "Called Off": "cancelled", "Late Show (sold out)": "sold_out"}


def test_listing_pages_report_where_the_listing_was_cut(site):
    from show_aggregator.sources.base import fetch_listing_pages

    def page(n, more=True):
        link = f"<a class='next' href='/shows?page={n + 1}'>Next</a>" if more else ""
        return f"<html><body><p>Page {n}</p>{link}</body></html>"

    def pages_for(**pagination):
        spec = make_spec(venue(type="jsonld", url="https://club.example/shows", source={"pagination": pagination}))
        with site.fetcher(retries=0) as fetcher:
            return fetch_listing_pages(spec.venues[0], RunContext(spec=spec, fetcher=fetcher, now=NOW))

    site.add("https://club.example/shows", page(1))
    site.add("https://club.example/shows?page=2", page(2))
    site.add("https://club.example/shows?page=3", page(3, more=False))
    whole = pages_for(next_selector="a.next", max_pages=5)
    assert (len(whole), whole.failed, whole.cut_short, whole.notes) == (3, False, False, [])
    exact = pages_for(next_selector="a.next", max_pages=3)  # the limit is reached exactly where the listing ends
    assert (len(exact), exact.cut_short) == (3, False)
    cut = pages_for(next_selector="a.next", max_pages=2)
    assert (len(cut), cut.failed, cut.cut_short) == (2, False, True) and "max_pages=2" in cut.notes[0]
    site.add("https://club.example/shows?page=2", "busy", status=500)
    broken = pages_for(next_selector="a.next", max_pages=5)
    assert (len(broken), broken.failed, broken.cut_short) == (1, True, False) and "HTTP 500" in broken.notes[0]

    template = "https://club.example/list/{page}"
    site.add("https://club.example/shows", page(0, more=False))
    for n in (1, 2, 3):
        site.add(f"https://club.example/list/{n}", f"<html><body><p>Numbered page {n}</p></body></html>")
    ended = pages_for(url_template=template, start=1, max_pages=6)  # page 4 answers 404: that is how such a listing ends
    assert (len(ended), ended.failed, ended.cut_short, ended.notes) == (4, False, False, [])
    capped = pages_for(url_template=template, start=1, max_pages=3)
    assert (len(capped), capped.cut_short) == (3, True)
    site.add("https://club.example/list/2", "busy", status=500)
    failed = pages_for(url_template=template, start=1, max_pages=6)
    assert (len(failed), failed.failed) == (2, True) and "listing page 2 could not be read" in failed.notes[0]


# -- third review round -----------------------------------------------------------


def test_ical_a_rule_with_no_interval_is_skipped_instead_of_hanging_the_run():
    for rule in ("FREQ=WEEKLY;INTERVAL=0", "FREQ=DAILY;INTERVAL=0", "FREQ=YEARLY;INTERVAL=0;UNTIL=20280101T000000Z"):
        parsed = parse_all(bare_calendar(f"UID:stuck@venue\nDTSTART;TZID=America/New_York:20270105T200000\nRRULE:{rule}\nSUMMARY:Stuck", *UPCOMING_ONLY))
        assert [e.title for e in parsed.events] == ["Alpha", "Bravo", "Charlie"]
        assert parsed.unread == ["stuck@venue"]


def test_ical_a_series_the_library_rejects_is_reported_and_not_counted_as_gone(site, tmp_path):
    from show_aggregator.pipeline import crawl

    good = "UID:jam@venue\nDTSTART;TZID=America/New_York:20270105T200000\nRRULE:FREQ=WEEKLY;COUNT=10\nSUMMARY:Jam Night"
    spec = ical_venue(complete_feed=True)
    site.add("https://hall.example/cal.ics", bare_calendar(good, *UPCOMING_ONLY), content_type="text/calendar")
    with site.fetcher() as fetcher:
        states, _ = crawl(spec, tmp_path, NOW, fetcher=fetcher)
    assert sum(1 for e in states["hall"].events.values() if e.title == "Jam Night") == 10
    for rule in ("FREQ=WEEKLY;COUNT=10;BYDAY=TU;X-EVOLUTION-ENDDATE=20271001T000000Z", "FREQ=WEEKLY;COUNT=-1", "FREQ=MONTHLY;BYDAY=TU;BYSETPOS=400", "FREQ=DAILY;BYHOUR=25"):
        parsed = parse_all(bare_calendar(good.replace("FREQ=WEEKLY;COUNT=10", rule), *UPCOMING_ONLY))
        assert [e.title for e in parsed.events] == ["Alpha", "Bravo", "Charlie"] and parsed.unread == ["jam@venue"], rule
        assert parsed.notes == ["1 event(s) in the feed could not be read and were skipped"]
    # The exporter starts writing the rule in a form that cannot be read: the nights on file stay as they are.
    site.add("https://hall.example/cal.ics", bare_calendar(good.replace("COUNT=10", "COUNT=-1"), *UPCOMING_ONLY), content_type="text/calendar")
    for step in (1, 2, 3):
        with site.fetcher() as fetcher:
            states, report = crawl(spec, tmp_path, NOW + step * dt.timedelta(days=1), fetcher=fetcher)
        assert report.venues[0].unlisted == 0
    assert sum(1 for e in states["hall"].events.values() if e.title == "Jam Night" and e.listed) == 10


def test_ical_one_event_with_an_unusable_value_costs_only_itself():
    bad = [
        "UID:x@venue\nDTSTART:20270110T200000Z\nDTEND:99991231T235959Z\nSUMMARY:Until Further Notice",
        "UID:x@venue\nDTSTART;VALUE=DATE:20270110\nDTEND;VALUE=DATE:99991231\nSUMMARY:Until Further Notice",
        "UID:x@venue\nDTSTART:20270110T200000Z\nDURATION:P99999999D\nSUMMARY:Until Further Notice",
        "UID:x@venue\nDTSTART:20270110T200000Z\nSEQUENCE:abc\nSUMMARY:Until Further Notice",
        "UID:x@venue\nDTSTART:20270110T200000Z\nRDATE:210000\nSUMMARY:Odd Extra Date",
        "UID:x@venue\nDTSTART:200000\nSUMMARY:No Date At All",
    ]
    end_of_time = parse_all(bare_calendar("UID:x@venue\nDTSTART;VALUE=DATE:99991230\nRRULE:FREQ=DAILY\nSUMMARY:End Of Time", *UPCOMING_ONLY))
    assert [e.title for e in end_of_time.events] == ["Alpha", "Bravo", "Charlie"]  # far outside the window: simply not there
    for block in bad:
        parsed = parse_all(bare_calendar(block, *UPCOMING_ONLY))
        titles = [e.title for e in parsed.events]
        assert {"Alpha", "Bravo", "Charlie"} <= set(titles), block
        if "Until Further Notice" in titles:  # the placeholder end is dropped, the show is kept
            event = next(e for e in parsed.events if e.title == "Until Further Notice")
            assert event.end is None and event.end_day is None and parsed.unread == []
        else:
            assert parsed.unread == ["x@venue"], block


def test_ical_an_event_still_in_progress_does_not_make_a_feed_the_whole_calendar():
    exhibit = "UID:exhibit@venue\nDTSTART;VALUE=DATE:20261205\nDTEND;VALUE=DATE:20270201\nSUMMARY:Lobby Exhibit"
    jam = "UID:jam@venue\nDTSTART;TZID=America/New_York:20261006T200000\nRRULE:FREQ=WEEKLY\nSUMMARY:Weekly Jam"
    jam_to_march = jam.replace("FREQ=WEEKLY", "FREQ=WEEKLY;UNTIL=20270301T000000Z")
    ended_series = jam.replace("FREQ=WEEKLY", "FREQ=WEEKLY;UNTIL=20261101T000000Z")
    ended_exhibit = "UID:old@venue\nDTSTART;VALUE=DATE:20261101\nDTEND;VALUE=DATE:20261201\nSUMMARY:Autumn Exhibit"
    far_off = "UID:far@venue\nDTSTART;TZID=America/New_York:20280105T200000\nSUMMARY:Next Winter"
    for extra, whole in ((exhibit, False), (jam, False), (jam_to_march, False), (ended_series, True), (ended_exhibit, True), (far_off, True)):
        assert parse_all(bare_calendar(extra, *UPCOMING_ONLY)).open_ended is whole, extra


def test_ical_a_series_reaching_absurdly_far_back_is_skipped_and_many_fail_the_feed(monkeypatch):
    import time

    from show_aggregator.sources import ical

    ancient = "UID:old{n}@venue\nDTSTART:00010105T200000Z\nRRULE:FREQ=DAILY\nSUMMARY:Since Year One"
    started = time.monotonic()
    parsed = parse_all(bare_calendar(*[ancient.format(n=n) for n in range(100)], *UPCOMING_ONLY))
    assert time.monotonic() - started < 5
    assert [e.title for e in parsed.events] == ["Alpha", "Bravo", "Charlie"] and len(parsed.unread) == 100
    # An ordinary long-running series is read as before.
    since_2015 = "UID:jam@venue\nDTSTART;TZID=America/New_York:20150106T200000\nRRULE:FREQ=WEEKLY\nSUMMARY:Weekly Jam"
    assert sum(1 for e in parse_all(bare_calendar(since_2015)).events if e.title == "Weekly Jam") > 20
    monkeypatch.setattr(ical, "MAX_BEFORE_TOTAL", 1000)
    with pytest.raises(SourceError, match="reach too far back"):
        parse_all(bare_calendar(*[since_2015.replace("jam@", f"jam{n}@") for n in range(3)]))


def test_ical_many_rule_lines_count_together_towards_the_per_day_limit():
    lines = "\n".join(f"RRULE:FREQ=DAILY;BYHOUR={hour}" for hour in range(18, 24))
    parsed = parse_all(bare_calendar(f"UID:flood@venue\nDTSTART;TZID=America/New_York:20270105T180000\n{lines}\nSUMMARY:Flood", *UPCOMING_ONLY))
    assert [e.title for e in parsed.events] == ["Alpha", "Bravo", "Charlie"] and parsed.unread == ["flood@venue"]
    two_sets = "UID:sets@venue\nDTSTART;TZID=America/New_York:20270105T190000\nRRULE:FREQ=WEEKLY;COUNT=2;BYHOUR=19\nRRULE:FREQ=WEEKLY;COUNT=2;BYHOUR=21\nSUMMARY:Two Sets"
    assert sum(1 for e in parse_all(bare_calendar(two_sets)).events if e.title == "Two Sets") == 4


def test_ical_a_feed_full_of_unclosed_blocks_is_read_in_linear_time():
    import time

    from show_aggregator.sources.ical import load_calendar

    good = bare_calendar(*UPCOMING_ONLY).decode()
    for junk in ("BEGIN:VALARM\r\n", "BEGIN:VEVENT\r\n"):
        body = good.replace("END:VCALENDAR", junk * 60_000 + "END:VCALENDAR").encode()
        started = time.monotonic()
        try:
            load_calendar(body)
        except SourceError:
            pass  # not a calendar any more is a fine answer; taking minutes over it is not
        assert time.monotonic() - started < 10
    # Alarms are still dropped and a broken event is still salvaged around.
    alarmed = good.replace("SUMMARY:Alpha", "SUMMARY:Alpha\r\nBEGIN:VALARM\r\nTRIGGER:garbage\r\nEND:VALARM")
    assert [e.title for e in parse_all(alarmed.encode()).events] == ["Alpha", "Bravo", "Charlie"]


def test_structured_sources_publish_only_web_links(site, tmp_path):
    from show_aggregator.pipeline import crawl
    from show_aggregator.render import write_feeds

    odd = "UID:odd@venue\nDTSTART;TZID=America/New_York:20270108T200000\nURL:javascript:alert(document.domain)\nSUMMARY:Odd Link"
    spec = ical_venue()
    site.add("https://hall.example/cal.ics", bare_calendar(odd, *UPCOMING_ONLY[1:]), content_type="text/calendar")
    with site.fetcher() as fetcher:
        states, _ = crawl(spec, tmp_path / "state", NOW, fetcher=fetcher)
    write_feeds(spec, states, tmp_path / "out", NOW)
    assert "javascript" not in (tmp_path / "out/all.ics").read_text()
    assert next(e for e in states["hall"].events.values() if e.title == "Odd Link").url is None


def test_jsonld_a_date_only_listing_and_its_timed_event_page_are_one_show(site):
    listing = (
        "<html><body><a href='/shows/band'>Band</a><a href='/shows/other'>Other</a>"
        + page_with(music_event("The Band", "2027-01-09"), music_event("Other Act", "2027-01-10"), music_event("Listing Only", "2027-01-11"))
        + "</body></html>"
    )
    site.add("https://club.example/shows", listing)
    site.add("https://club.example/shows/band", page_with(music_event("The Band", "2027-01-09T20:00:00-05:00")))
    site.add("https://club.example/shows/other", page_with(music_event("Other Act", "2027-01-10T21:00:00-05:00")))
    spec = make_spec(venue(type="jsonld", url="https://club.example/shows", source={"detail_links": {"pattern": "/shows/[^/]+$"}}))
    result = collect(spec, site)
    assert sorted((e.title, e.start is not None) for e in result.events) == [("Listing Only", False), ("Other Act", True), ("The Band", True)]


def test_a_numbered_listing_that_ends_exactly_at_the_page_limit_is_not_called_cut_short(site):
    from show_aggregator.sources.base import fetch_listing_pages

    def pages_for(max_pages):
        spec = make_spec(venue(type="jsonld", url="https://club.example/shows", source={"pagination": {"url_template": "https://club.example/shows/page/{page}", "max_pages": max_pages}}))
        with site.fetcher(retries=0) as fetcher:
            return fetch_listing_pages(spec.venues[0], RunContext(spec=spec, fetcher=fetcher, now=NOW))

    site.add("https://club.example/shows", "<p>Page 1</p>")
    site.add("https://club.example/shows/page/2", "<p>Page 2</p>")
    site.add("https://club.example/shows/page/3", "<p>Page 3</p>")
    exact = pages_for(3)  # page 4 answers 404: the listing ends here
    assert (len(exact), exact.cut_short, exact.failed, exact.notes) == (3, False, False, [])
    assert site.urls()[-1] == "https://club.example/shows/page/4"  # asked for only to find that out
    cut = pages_for(2)
    assert (len(cut), cut.cut_short) == (2, True) and "max_pages=2" in cut.notes[0]
    assert [page.url for page in cut] == ["https://club.example/shows", "https://club.example/shows/page/2"]
    site.add("https://club.example/shows/page/4", "busy", status=500)
    unsure = pages_for(3)  # the page past the limit cannot be read: no telling, so the listing is not called whole
    assert (len(unsure), unsure.cut_short, unsure.failed) == (3, True, False) and "could not tell" in unsure.notes[0]


# -- follow-ups to the third review round ---------------------------------------


def test_ical_an_event_nested_inside_another_is_not_expanded_unchecked():
    import threading

    nested = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//venue//EN\r\n"
        "BEGIN:VEVENT\r\nUID:outer@venue\r\nDTSTART;TZID=America/New_York:20270108T200000\r\nSUMMARY:Outer\r\n"
        "BEGIN:VEVENT\r\nUID:inner@venue\r\nDTSTART;TZID=America/New_York:20270105T200000\r\nRRULE:FREQ=WEEKLY;INTERVAL=0\r\nSUMMARY:Inner\r\nEND:VEVENT\r\n"
        "END:VEVENT\r\nEND:VCALENDAR\r\n"
    ).encode()
    done = []
    worker = threading.Thread(target=lambda: done.append(parse_all(nested)), daemon=True)
    worker.start()
    worker.join(10)
    assert done and [e.title for e in done[0].events] == ["Outer"]


def test_ical_the_feeds_declared_zone_still_applies_to_its_utc_series():
    # Tuesday 8pm Eastern, written in UTC with the zone declared once for the whole feed.
    body = (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//venue//EN\r\nX-WR-TIMEZONE:America/New_York\r\n"
        "BEGIN:VEVENT\r\nUID:jam@venue\r\nDTSTART:20270106T010000Z\r\nRRULE:FREQ=WEEKLY\r\nSUMMARY:Tuesday Jam\r\nEND:VEVENT\r\n"
        "END:VCALENDAR\r\n"
    ).encode()
    nights = [e for e in parse_all(body).events if e.title == "Tuesday Jam"]
    assert len(nights) > 15
    assert {(e.start.astimezone(NY).weekday(), e.start.astimezone(NY).hour) for e in nights} == {(1, 20)}  # also after the clocks change in March


def test_ical_an_entry_with_a_placeholder_end_counts_as_still_running():
    for end in ("DTEND;VALUE=DATE:99991231", "DTEND;VALUE=DATE:20290101"):
        exhibit = f"UID:exhibit@venue\nDTSTART;VALUE=DATE:20261205\n{end}\nSUMMARY:Lobby Exhibit"
        assert parse_all(bare_calendar(exhibit, *UPCOMING_ONLY)).open_ended is False, end
    timed = "UID:open@venue\nDTSTART:20261205T200000Z\nDTEND:99991231T235959Z\nSUMMARY:Until Further Notice"
    assert parse_all(bare_calendar(timed, *UPCOMING_ONLY)).open_ended is False
    endless = "UID:open@venue\nDTSTART:20261205T200000Z\nDURATION:P99999999D\nSUMMARY:Until Further Notice"
    assert parse_all(bare_calendar(endless, *UPCOMING_ONLY)).open_ended is False


def test_ical_a_repeating_entry_does_not_stretch_what_a_feed_of_upcoming_events_vouches_for(site, tmp_path):
    from show_aggregator.pipeline import crawl

    jam = "UID:jam@venue\nDTSTART;TZID=America/New_York:20261006T200000\nRRULE:FREQ=WEEKLY\nSUMMARY:Weekly Jam"
    far_off = "UID:far@venue\nDTSTART;TZID=America/New_York:20270410T200000\nSUMMARY:Spring Show"
    announced = "UID:new@venue\nDTSTART;TZID=America/New_York:20270105T200000\nSUMMARY:Just Announced"
    spec = ical_venue()
    site.add("https://hall.example/cal.ics", bare_calendar(jam, *UPCOMING_ONLY, far_off), content_type="text/calendar")
    assert parse_all(bare_calendar(jam, *UPCOMING_ONLY, far_off)).reach == dt.date(2027, 4, 10)
    with site.fetcher() as fetcher:
        crawl(spec, tmp_path, NOW, fetcher=fetcher)
    # A nearer show is announced and the furthest one drops off the end of the export.
    site.add("https://hall.example/cal.ics", bare_calendar(jam, announced, *UPCOMING_ONLY), content_type="text/calendar")
    for step in (1, 2, 3):
        with site.fetcher() as fetcher:
            states, report = crawl(spec, tmp_path, NOW + step * dt.timedelta(days=1), fetcher=fetcher)
        assert report.venues[0].unlisted == 0
    spring = next(e for e in states["hall"].events.values() if e.title == "Spring Show")
    assert spring.listed and spring.missing_count == 0


def test_jsonld_a_listing_sites_at_venue_suffix_is_dropped_from_the_title():
    from show_aggregator.sources.jsonld import parse_event

    spec = make_spec(venue(type="jsonld", name="Thirsty First"))
    club = spec.venues[0]
    def title(name):
        return parse_event({"@type": "MusicEvent", "name": name, "startDate": "2027-01-09T20:00:00-05:00"}, club, NY, "https://listing.example/v").title
    assert title("Moral Injury @ Thirsty First") == "Moral Injury"
    assert title("Moral Injury at thirsty first") == "Moral Injury"
    assert title("Live @ Thirsty First Sessions") == "Live @ Thirsty First Sessions"  # only at the end
    assert title("@ Thirsty First") == "@ Thirsty First"  # nothing would be left
