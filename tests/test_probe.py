"""The probe: does it recommend the cheapest reliable way to read a page?"""

import json

from show_aggregator.probe import _guess_name, format_report, probe

from conftest import NOW
from test_sources_structured import ICS, music_event, page_with, squarespace_article


def run(site, url, **options):
    with site.fetcher() as fetcher:
        return probe(url, fetcher=fetcher, now=NOW, **options)


def kinds(report):
    return {f.kind: f.works for f in report.findings}


def test_wordpress_events_api_wins_over_everything_else(site):
    api = {"total": 40, "events": [{"id": 1, "title": "API Band", "start_date": "2027-01-09 20:00:00", "end_date": "2027-01-09 22:00:00", "url": "https://club.example/event/1/"}]}
    site.add("https://club.example/wp-json/tribe/events/v1/events", json.dumps(api), content_type="application/json")
    site.add("https://club.example/calendar/", "<html><head><title>Events – The Club</title></head><body class='tribe-events'>" + "".join(f"<p>Jan {i + 9}: show number {i}</p>" for i in range(8)) + "</body></html>")
    site.add("https://club.example/calendar/?ical=1", ICS, content_type="text/calendar")
    report = run(site, "https://club.example/calendar/", city="rivertown")
    assert report.recommended.kind == "tribe" and report.recommended.count == 40
    assert kinds(report)["ical"] and kinds(report)["html"]
    assert "type: tribe" in report.entry and "name: The Club" in report.entry and "city: rivertown" in report.entry
    assert "Recommended: tribe" in format_report(report)


def test_no_browser_advice_when_a_structured_source_was_found(site):
    api = {"total": 12, "events": [{"id": 1, "title": "API Band", "start_date": "2027-01-09 20:00:00", "end_date": "2027-01-09 22:00:00", "url": "https://club.example/event/1/"}]}
    site.add("https://club.example/wp-json/tribe/events/v1/events", json.dumps(api), content_type="application/json")
    site.add("https://club.example/calendar/", "<html><head><title>Events</title></head><body><div id='calendar'></div></body></html>")
    report = run(site, "https://club.example/calendar/")
    assert report.recommended.kind == "tribe" and not any("--browser" in note for note in report.advice)


def test_a_linked_calendar_feed_is_found(site):
    site.add("https://hall.example/events", "<html><body><a href='/events.ics'>Subscribe</a></body></html>")
    site.add("https://hall.example/events.ics", ICS, content_type="text/calendar")
    report = run(site, "https://hall.example/events")
    assert report.recommended.kind == "ical" and report.recommended.source == {"type": "ical", "url": "https://hall.example/events.ics"}


def test_squarespace_event_lists_are_recognised(site):
    html = "<html><head><script>Static.SQUARESPACE_CONTEXT = {};</script></head><body>" + squarespace_article("Quartet", "2027-01-09", "19:00", "21:30", "abc") + "</body></html>"
    site.add("https://club.example/events", html)
    report = run(site, "https://club.example/events")
    assert report.recommended.kind == "squarespace"
    assert not any("format=json" in url for url in site.urls())


def test_embedded_schema_events_beat_reading_with_a_model(site):
    events = [music_event(f"Show {i}", f"2027-01-{i + 10}T20:00:00") for i in range(6)]
    body = page_with(*events).replace("</body>", "".join(f"<p>January {i + 10} at 8pm: Show {i}</p>" for i in range(6)) + "</body>")
    site.add("https://club.example/", body)
    report = run(site, "https://club.example/")
    assert report.recommended.kind == "jsonld" and kinds(report)["html"]


def test_plain_listings_need_a_model_and_say_so(site):
    rows = "".join(f"<p>Karaoke Night, January {i + 1}, 8:00 PM</p>" for i in range(10))
    site.add("https://bar.example/music", f"<html><head><title>Live Music | Corner Bar</title></head><body>{rows}</body></html>")
    report = run(site, "https://bar.example/music")
    assert report.recommended.kind == "html" and report.recommended.source == {"type": "html", "url": "https://bar.example/music"}
    assert any("needs a model" in note for note in report.advice)
    assert "name: Corner Bar" in report.entry



def test_a_listing_kept_as_page_data_is_read_by_its_records(site):
    import json

    shows = ",".join('{"title":"Band %d","updated":"2026-12-01","startsAt":"2027-01-%02dT01:00:00.000Z","endsAt":null}' % (n, n) for n in range(1, 9))
    stream = "".join(f"<script>self.__next_f.push({json.dumps([1, piece])})</script>" for piece in ('4:["$","$L2",null,{"shows":[' + shows[:300], shows[300:] + "]}]\n"))
    site.add("https://next.example/events", f"<html><head><title>Events</title></head><body><h1>Events</h1>{stream}</body></html>")
    found = run(site, "https://next.example/events").recommended
    assert found.kind == "script data" and found.count == 8
    assert found.source == {"type": "html", "url": "https://next.example/events", "script_records": "startsAt"}
    # Data written as program text cannot be read record by record: the scripts are read whole.
    rows = ",".join("{title: 'Band %d', postID: %d, start: '2027-01-%02dT20:00:00'}" % (n, n, n) for n in range(1, 9))
    site.add("https://old.example/events", f"<html><head><title>Events</title></head><body><h1>Events</h1><script>var events = [{rows}];</script></body></html>")
    assert run(site, "https://old.example/events").recommended.source["include_scripts"]


def test_an_empty_shell_page_suggests_the_browser(site):
    site.add("https://app.example/events", "<html><body><div id='root'></div><script src='/app.js'></script></body></html>")
    report = run(site, "https://app.example/events")
    assert report.recommended is None
    assert any("--browser" in note for note in report.advice)
    assert "No way of reading this page was found." in format_report(report)


def test_a_page_of_flyers_is_recognised(site):
    images = "".join(f"<img src='/flyers/week{i}.jpg' width='900'>" for i in range(3))
    site.add("https://diy.example/", f"<html><body><p>Shows</p>{images}</body></html>")
    report = run(site, "https://diy.example/")
    assert report.recommended.kind == "images"


def test_an_unreachable_page_is_reported_not_raised(site):
    report = run(site, "https://gone.example/events")
    assert report.error and "404" in report.error and report.recommended is None
    assert "Could not fetch the page" in format_report(report)
    assert json.dumps(report.to_dict())  # the report serialises for --json


def test_venue_names_are_guessed_from_page_titles():
    assert _guess_name("Events from Sat, December 26 – Sun, July 25, 2027 – The Rockwell", "https://x.example/") == "The Rockwell"
    assert _guess_name("Upcoming Events | The Center for the Arts", "https://x.example/") == "The Center for the Arts"
    assert _guess_name("Midway Cafe", "https://x.example/") == "Midway Cafe"
    assert _guess_name(None, "https://www.x.example/") == "x.example"
