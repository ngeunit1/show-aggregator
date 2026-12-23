"""Feed rendering: what calendar apps will actually receive."""

import datetime as dt
import json
from zoneinfo import ZoneInfo

import icalendar

from show_aggregator.models import RawEvent
from show_aggregator.render import write_feeds
from show_aggregator.store import VenueState, merge

from conftest import NOW, make_spec, venue

NY = ZoneInfo("America/New_York")
DAY = dt.timedelta(days=1)


def raw(title, day=dt.date(2027, 1, 9), hour=20, **extra):
    start = dt.datetime(day.year, day.month, day.day, hour, 0, tzinfo=NY) if hour is not None else None
    return RawEvent(title=title, day=day, start=start, **extra)


def build(tmp_path, **top):
    spec = make_spec(
        venue("club", city="rivertown", type="html", name="The Club", address="1 Main St, Rivertown"),
        venue("hall", city="rivertown", type="html", name="Town Hall"),
        venue("barn", city="hillside", type="html", name="The Barn"),
        venue("shut", city="hillside", type="html", enabled=False),
        **top,
    )
    states = {v.id: VenueState(venue_id=v.id) for v in spec.venues}
    merge(states["club"], [raw("The Band", price="$15", doors=dt.datetime(2027, 1, 9, 19, 0, tzinfo=NY), url="https://club.example/band", categories=["Music"]), raw("Festival", day=dt.date(2027, 1, 15), hour=None, end_day=dt.date(2027, 1, 17), all_day=True)], spec.venue("club"), spec, NOW)
    merge(states["hall"], [raw("Lecture; with, commas\nand a newline", hour=18)], spec.venue("hall"), spec, NOW)
    merge(states["barn"], [raw("Barn Dance", day=dt.date(2027, 1, 10))], spec.venue("barn"), spec, NOW)
    return spec, states


def read(path):
    calendar = icalendar.Calendar.from_ical(path.read_bytes())
    return calendar, {str(e["SUMMARY"]): e for e in calendar.walk("VEVENT")}


def test_every_level_of_feed_is_written(tmp_path):
    spec, states = build(tmp_path)
    feeds, changed = write_feeds(spec, states, tmp_path, NOW)
    files = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob("*") if p.is_file())
    assert files == [".nojekyll", "all.ics", "cities/hillside.ics", "cities/rivertown.ics", "feeds.json", "index.html", "regions/metro.ics", "venues/barn.ics", "venues/club.ics", "venues/hall.ics"]
    counts = {f.path: f.events for f in feeds}
    assert counts == {"all.ics": 4, "regions/metro.ics": 4, "cities/rivertown.ics": 3, "cities/hillside.ics": 1, "venues/club.ics": 2, "venues/hall.ics": 1, "venues/barn.ics": 1}
    assert changed == len(files)
    assert json.loads((tmp_path / "feeds.json").read_text())[0]["kind"] == "all"


def test_venue_feed_contents(tmp_path):
    spec, states = build(tmp_path)
    write_feeds(spec, states, tmp_path, NOW)
    calendar, events = read(tmp_path / "venues/club.ics")
    assert str(calendar["X-WR-CALNAME"]) == "The Club" and calendar["METHOD"] == "PUBLISH"
    band = events["The Band"]
    assert band["DTSTART"].dt == dt.datetime(2027, 1, 10, 1, 0, tzinfo=dt.timezone.utc)
    assert band["DTEND"].dt - band["DTSTART"].dt == dt.timedelta(hours=2)
    assert str(band["LOCATION"]) == "The Club, 1 Main St, Rivertown"
    assert str(band["URL"]) == "https://club.example/band"
    assert str(band["STATUS"]) == "CONFIRMED" and str(band["TRANSP"]) == "TRANSPARENT"
    text = str(band["DESCRIPTION"])
    assert "Doors: 7:00 PM" in text and "Price: $15" in text and "Details: https://club.example/band" in text
    festival = events["Festival"]
    assert festival["DTSTART"].dt == dt.date(2027, 1, 15) and festival["DTEND"].dt == dt.date(2027, 1, 18)  # exclusive end


def test_aggregate_feeds_name_the_venue_and_share_uids_with_venue_feeds(tmp_path):
    spec, states = build(tmp_path)
    write_feeds(spec, states, tmp_path, NOW)
    _, city = read(tmp_path / "cities/rivertown.ics")
    _, club = read(tmp_path / "venues/club.ics")
    assert "The Band @ The Club" in city and "Lecture; with, commas and a newline @ Town Hall" in city
    assert str(city["The Band @ The Club"]["UID"]) == str(club["The Band"]["UID"])
    _, everything = read(tmp_path / "all.ics")
    assert "Barn Dance @ The Barn" in everything


def test_rendering_is_deterministic_and_rewrites_nothing_when_unchanged(tmp_path):
    spec, states = build(tmp_path)
    write_feeds(spec, states, tmp_path, NOW)
    before = (tmp_path / "all.ics").read_bytes()
    _, changed = write_feeds(spec, states, tmp_path, NOW + dt.timedelta(hours=6))
    assert changed == 0 and (tmp_path / "all.ics").read_bytes() == before
    assert b"DTSTAMP:20261222T150000Z" in before  # the stamp is the event's last change, not the run time


def test_a_vanished_show_is_published_as_cancelled_with_an_explanation(tmp_path):
    spec, states = build(tmp_path)
    club = spec.venue("club")
    keep = raw("Festival", day=dt.date(2027, 1, 15), hour=None, end_day=dt.date(2027, 1, 17), all_day=True)
    for step in (1, 2):
        merge(states["club"], [keep], club, spec, NOW + step * DAY)
    write_feeds(spec, states, tmp_path, NOW + 2 * DAY)
    _, events = read(tmp_path / "venues/club.ics")
    gone = events["No longer listed: The Band"]
    assert str(gone["STATUS"]) == "CANCELLED" and int(gone["SEQUENCE"]) == 1
    assert "no longer appears on the venue's listing" in str(gone["DESCRIPTION"])


def test_cancelled_and_sold_out_shows_are_labelled(tmp_path):
    spec, states = build(tmp_path)
    merge(states["barn"], [raw("Barn Dance", day=dt.date(2027, 1, 10), status="cancelled"), raw("Hoedown", day=dt.date(2027, 1, 11), status="sold_out")], spec.venue("barn"), spec, NOW + DAY)
    write_feeds(spec, states, tmp_path, NOW + DAY)
    _, events = read(tmp_path / "venues/barn.ics")
    assert str(events["CANCELLED: Barn Dance"]["STATUS"]) == "CANCELLED"
    assert str(events["Hoedown (sold out)"]["STATUS"]) == "CONFIRMED"


def test_long_past_and_far_future_events_are_left_out(tmp_path):
    spec, states = build(tmp_path, defaults={"horizon_days": 30, "keep_past_days": 1})
    merge(states["hall"], [raw("Lecture; with, commas\nand a newline", hour=18), raw("Far Away", day=dt.date(2027, 6, 1))], spec.venue("hall"), spec, NOW)
    write_feeds(spec, states, tmp_path, NOW)
    assert set(read(tmp_path / "venues/hall.ics")[1]) == {"Lecture; with, commas and a newline"}
    write_feeds(spec, states, tmp_path, NOW + 30 * DAY)
    assert read(tmp_path / "venues/hall.ics")[1] == {}


def test_feeds_of_removed_venues_are_deleted(tmp_path):
    spec, states = build(tmp_path)
    write_feeds(spec, states, tmp_path, NOW)
    smaller = make_spec(venue("club", city="rivertown", type="html", name="The Club"))
    write_feeds(smaller, states, tmp_path, NOW)
    assert not (tmp_path / "venues/barn.ics").exists() and not (tmp_path / "cities/hillside.ics").exists()
    assert (tmp_path / "venues/club.ics").exists()


def test_index_page_escapes_names_and_offers_subscribe_links(tmp_path):
    spec = make_spec(venue("club", type="html", name="Rock & <Roll> Club"), publish={"repo": "git@github.com:someone/feeds.git", "base_url": "https://someone.github.io/feeds/"})
    write_feeds(spec, {"club": VenueState(venue_id="club")}, tmp_path, NOW)
    page = (tmp_path / "index.html").read_text()
    assert "Rock &amp; &lt;Roll&gt; Club" in page and "<Roll>" not in page
    assert "webcal://someone.github.io/feeds/venues/club.ics" in page
    assert "https://someone.github.io/feeds/all.ics" in page


def test_a_stored_placeholder_end_date_cannot_break_the_feeds(tmp_path):
    spec, states = build(tmp_path)
    festival = next(e for e in states["club"].events.values() if e.title == "Festival")
    festival.end_day = dt.date(9999, 12, 31)  # as an older state file might hold
    write_feeds(spec, states, tmp_path / "out", NOW)
    calendar = icalendar.Calendar.from_ical((tmp_path / "out/venues/club.ics").read_bytes())
    event = next(e for e in calendar.walk("VEVENT") if str(e["SUMMARY"]) == "Festival")
    assert event["DTSTART"].dt == dt.date(2027, 1, 15) and event["DTEND"].dt == dt.date(2027, 1, 16)  # one day, not for ever
