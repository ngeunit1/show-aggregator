"""Whole runs: crawl, merge, render, report, through the command line where it matters."""

import datetime as dt
import json

import icalendar
import pytest

from show_aggregator import cli
from show_aggregator.extract import ExtractionUnavailable
from show_aggregator.pipeline import crawl, format_summary
from show_aggregator.render import write_feeds

from conftest import NOW, make_spec, venue
from test_sources_model import FakeExtractor, extracted

DAY = dt.timedelta(days=1)

TRIBE = {"events": [{"id": 1, "title": "API Band", "start_date": "2027-01-09 20:00:00", "end_date": "2027-01-09 20:00:00", "url": "https://club.example/event/1/"}, {"id": 2, "title": "Karaoke Night", "start_date": "2027-01-10 21:00:00", "end_date": "2027-01-10 23:00:00", "url": "https://club.example/event/2/"}]}
LISTING = "<html><body><div><h2>Saturday January 9</h2><p>Page Band plays at 8pm, tickets $15 at the door, all ages welcome</p></div></body></html>"


def two_venue_spec(**top):
    return make_spec(
        venue("club", type="tribe", url="https://club.example", filters={"exclude_title": ["karaoke"]}),
        venue("hall", city="hillside", type="html", url="https://hall.example/shows"),
        **top,
    )


def serve(site):
    site.add("https://club.example/wp-json/tribe/events/v1/events", json.dumps(TRIBE), content_type="application/json")
    site.add("https://hall.example/shows", LISTING)


def test_a_full_run_reads_merges_and_renders(site, tmp_path):
    serve(site)
    spec = two_venue_spec()
    fake = FakeExtractor([extracted("Page Band")])
    with site.fetcher() as fetcher:
        states, report = crawl(spec, tmp_path / "state", NOW, fetcher=fetcher, extractor=fake)
    assert [(v.venue_id, v.status, v.events_read, v.added, v.filtered) for v in report.venues] == [("club", "ok", 2, 1, 1), ("hall", "ok", 1, 1, 0)]
    assert report.llm_calls == 1 and report.cost_usd == pytest.approx(0.001)
    feeds, changed = write_feeds(spec, states, tmp_path / "out", NOW)
    everything = icalendar.Calendar.from_ical((tmp_path / "out/all.ics").read_bytes())
    assert sorted(str(e["SUMMARY"]) for e in everything.walk("VEVENT")) == ["API Band @ Club", "Page Band @ Hall"]
    assert (tmp_path / "state/venues/club.json").exists() and (tmp_path / "state/cache/hall.json").exists()
    summary = format_summary(report)
    assert "2 of 2 venues read successfully." in summary and "Model use: 1 calls" in summary


def test_one_failing_venue_does_not_disturb_the_others_or_its_own_stored_events(site, tmp_path):
    serve(site)
    spec = two_venue_spec()
    state_dir = tmp_path / "state"
    with site.fetcher() as fetcher:
        crawl(spec, state_dir, NOW, fetcher=fetcher, extractor=FakeExtractor([extracted("Page Band")]))
    site.add("https://hall.example/shows", status=500)
    with site.fetcher(retries=0) as fetcher:
        states, report = crawl(spec, state_dir, NOW + DAY, fetcher=fetcher, extractor=FakeExtractor())
    hall = next(v for v in report.venues if v.venue_id == "hall")
    assert hall.status == "failed" and "HTTP 500" in hall.error and hall.stored == 1
    assert next(v for v in report.venues if v.venue_id == "club").status == "ok"
    assert [e.title for e in states["hall"].events.values()] == ["Page Band"]
    assert states["hall"].consecutive_failures == 1 and states["hall"].last_success == NOW
    assert "1 of 2 venues read successfully." in format_summary(report)


def test_repeated_failures_are_called_out(site, tmp_path):
    serve(site)
    spec = two_venue_spec()
    site.add("https://hall.example/shows", status=404)
    for step in range(3):
        with site.fetcher() as fetcher:
            _, report = crawl(spec, tmp_path / "state", NOW + step * DAY, fetcher=fetcher, extractor=FakeExtractor())
    hall = next(v for v in report.venues if v.venue_id == "hall")
    assert hall.consecutive_failures == 3 and any("3 runs in a row" in note for note in hall.notes)
    assert "HTTP 404; failed 3 runs in a row" in format_summary(report)


def test_a_bug_in_one_source_is_contained(site, tmp_path, monkeypatch):
    serve(site)
    spec = two_venue_spec()

    def explode(venue, ctx):
        raise RuntimeError("boom")

    from show_aggregator import sources

    monkeypatch.setitem(sources.COLLECTORS, "tribe", explode)
    with site.fetcher() as fetcher:
        _, report = crawl(spec, tmp_path / "state", NOW, fetcher=fetcher, extractor=FakeExtractor([extracted("Page Band")]))
    assert [(v.venue_id, v.status) for v in report.venues] == [("club", "failed"), ("hall", "ok")]
    assert "unexpected RuntimeError: boom" in report.venues[0].error


def test_model_unavailable_fails_only_the_venues_that_need_it(site, tmp_path):
    serve(site)
    spec = two_venue_spec()

    class NoCredits(FakeExtractor):
        def extract_text(self, req, text):
            self.unavailable = "the Console organization is out of API credits"
            raise ExtractionUnavailable(self.unavailable)

    with site.fetcher() as fetcher:
        _, report = crawl(spec, tmp_path / "state", NOW, fetcher=fetcher, extractor=NoCredits())
    assert [(v.venue_id, v.status) for v in report.venues] == [("club", "ok"), ("hall", "failed")]
    assert "out of API credits" in format_summary(report)


def test_only_selected_venues_are_crawled_and_dry_runs_save_nothing(site, tmp_path):
    serve(site)
    spec = two_venue_spec()
    with site.fetcher() as fetcher:
        states, report = crawl(spec, tmp_path / "state", NOW, only={"club"}, fetcher=fetcher, extractor=FakeExtractor(), save=False)
    assert [(v.venue_id, v.status) for v in report.venues] == [("club", "ok"), ("hall", "skipped")]
    assert not any("hall.example" in url for url in site.urls())
    assert not (tmp_path / "state" / "venues").exists()
    assert len(states["club"].events) == 1


def test_disabled_venues_are_left_alone(site, tmp_path):
    serve(site)
    spec = make_spec(venue("club", type="tribe", url="https://club.example"), venue("hall", city="hillside", type="html", url="https://hall.example/shows", enabled=False))
    with site.fetcher() as fetcher:
        states, report = crawl(spec, tmp_path / "state", NOW, fetcher=fetcher, extractor=FakeExtractor())
    assert list(states) == ["club"] and [v.venue_id for v in report.venues] == ["club"]


# -- command line --------------------------------------------------------

SPEC_YAML = """
title: CLI Shows
defaults:
  request_delay_seconds: 0
regions:
  metro:
    name: Metro
    cities:
      rivertown: {name: Rivertown}
venues:
  - id: club
    name: The Club
    city: rivertown
    source: {type: tribe, url: "https://club.example"}
  - id: hall
    name: The Hall
    city: rivertown
    source: {type: html, url: "https://hall.example/shows"}
"""


@pytest.fixture
def project(site, tmp_path, monkeypatch):
    serve(site)
    spec_path = tmp_path / "venues.yaml"
    spec_path.write_text(SPEC_YAML, encoding="utf-8")
    from show_aggregator import pipeline

    monkeypatch.setattr(pipeline, "make_fetcher", lambda spec: site.fetcher())
    for name in ("SHOWS_SPEC", "SHOWS_STATE", "SHOWS_OUT", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    return ["--spec", str(spec_path), "--state", str(tmp_path / "state"), "--out", str(tmp_path / "out")], tmp_path


def test_cli_validate(project, capsys):
    args, tmp_path = project
    assert cli.main(["validate", "--spec", args[1]]) == 0
    assert "2 enabled venue(s)" in capsys.readouterr().out
    (tmp_path / "bad.yaml").write_text("venues: [", encoding="utf-8")
    assert cli.main(["validate", "--spec", str(tmp_path / "bad.yaml")]) == cli.EXIT_USAGE
    assert cli.main(["validate", "--spec", str(tmp_path / "missing.yaml")]) == cli.EXIT_USAGE


def test_cli_run_without_a_model_writes_feeds_and_a_report(project, capsys):
    args, tmp_path = project
    assert cli.main(["run", *args, "--no-llm"]) == 0
    out = capsys.readouterr().out
    # A venue that needs a model is skipped, not failed: its stored shows and failure count stay as they were.
    assert "1 of 1 venues read successfully." in out and "model use is switched off" in out
    report = json.loads((tmp_path / "state/report.json").read_text())
    assert [v["status"] for v in report["venues"]] == ["ok", "skipped"] and report["files_changed"] > 0
    assert (tmp_path / "out/venues/club.ics").exists() and (tmp_path / "out/venues/hall.ics").exists()
    assert cli.main(["run", *args, "--no-llm", "--strict"]) == cli.EXIT_OK
    assert cli.main(["run", *args, "--no-llm", "--venue", "hall"]) == cli.EXIT_OK
    assert json.loads((tmp_path / "state/venues/hall.json").read_text())["consecutive_failures"] == 0 if (tmp_path / "state/venues/hall.json").exists() else True
    assert cli.main(["run", *args, "--no-llm", "--venue", "nope"]) == cli.EXIT_USAGE


def test_cli_render_rebuilds_feeds_from_saved_state(project, capsys):
    args, tmp_path = project
    cli.main(["run", *args, "--no-llm"])
    (tmp_path / "out/all.ics").unlink()
    assert cli.main(["render", *args]) == 0
    assert (tmp_path / "out/all.ics").exists()
    assert "1 file(s) changed" in capsys.readouterr().out


def test_cli_publish_without_configuration_is_a_clear_failure(project, capsys):
    args, _ = project
    cli.main(["run", *args, "--no-llm"])
    assert cli.main(["publish", *args]) == cli.EXIT_FAILED
    assert "publish" in capsys.readouterr().err.lower()


def test_cli_preview_shows_what_a_model_would_read(project, capsys):
    args, _ = project
    assert cli.main(["preview", "--spec", args[1], "--venue", "hall"]) == 0
    out = capsys.readouterr().out
    assert "## Saturday January 9" in out and "tokens for the model" in out
    assert cli.main(["preview", "--spec", args[1], "--venue", "club"]) == 0
    assert "API Band" in capsys.readouterr().out


# -- fixes from review ---------------------------------------------------

def test_a_show_one_read_missed_is_checked_by_a_fresh_read_before_it_is_reported_gone(site, tmp_path):
    spec = make_spec(venue("hall", type="html", url="https://hall.example/shows"))
    both = [extracted("Page Band"), extracted("Second Act", date="2027-01-10")]
    answers = {1: both, 2: both[1:], 3: both}  # the second read overlooks a show; asked again, the model finds it
    fake = FakeExtractor(lambda n: answers[n])

    def run(step):
        with site.fetcher() as fetcher:
            states, report = crawl(spec, tmp_path / "state", NOW + step * DAY, fetcher=fetcher, extractor=fake)
        return states["hall"], report.venues[0]

    site.add("https://hall.example/shows", LISTING)
    run(0)
    site.add("https://hall.example/shows", LISTING.replace("all ages welcome", "all ages welcome, new poster"))
    state, _ = run(1)  # the page changed, so it is read again, and this time one show is overlooked
    assert next(e for e in state.events.values() if e.title == "Page Band").missing_count == 1
    state, venue_report = run(2)  # the page is unchanged: without a fresh read the same wrong answer would be replayed
    overlooked = next(e for e in state.events.values() if e.title == "Page Band")
    assert overlooked.listed and overlooked.missing_count == 0 and (venue_report.llm_calls, venue_report.cache_hits) == (1, 0)
    _, venue_report = run(3)  # nothing in doubt any more: back to the cache
    assert (venue_report.llm_calls, venue_report.cache_hits) == (0, 1) and len(fake.requests) == 3


def test_forced_fresh_reads_are_bounded(site, tmp_path):
    spec = make_spec(venue("hall", type="html", url="https://hall.example/shows"))
    near, far = extracted("Near", date="2027-01-05"), extracted("Far", date="2027-03-20")
    fake = FakeExtractor(lambda n: [near, far] if n == 1 else [extracted("Near", date="2027-01-05"), extracted("Later", date="2027-04-01")] if n == 2 else [near])
    site.add("https://hall.example/shows", LISTING)
    calls = []
    for step in range(7):
        if step == 1:
            site.add("https://hall.example/shows", LISTING.replace("8pm", "8:30pm"))
        if step == 2:
            site.add("https://hall.example/shows", LISTING.replace("8pm", "9pm"))
        with site.fetcher() as fetcher:
            _, report = crawl(spec, tmp_path / "state", NOW + step * DAY, fetcher=fetcher, extractor=fake)
        calls.append(report.venues[0].llm_calls)
    # "Far" was missed once and then fell outside what later reads cover, so it stays in doubt. The page is
    # re-read twice on that account and then the cache is trusted again, instead of paying for a call every run.
    assert calls == [1, 1, 1, 1, 0, 0, 0]


def test_a_dry_run_writes_nothing_at_all(site, tmp_path):
    serve(site)
    with site.fetcher() as fetcher:
        crawl(two_venue_spec(), tmp_path / "state", NOW, fetcher=fetcher, extractor=FakeExtractor(), save=False)
    assert not (tmp_path / "state").exists()


def test_the_browser_is_given_the_venues_own_time_zone(tmp_path):
    from show_aggregator.fetch import Page
    from show_aggregator.sources import RunContext, collect

    class Recorder:
        def __init__(self):
            self.calls = []

        def fetch(self, url, mode="http", options=None, **kwargs):
            self.calls.append((mode, kwargs))
            return Page(url=url, status=200, content_type="text/html; charset=utf-8", body=LISTING.encode(), rendered=True)

    spec = make_spec(venue("hall", type="html", url="https://hall.example/shows", timezone="America/Chicago", source={"fetch": "browser"}))
    recorder = Recorder()
    collect(spec.venues[0], RunContext(spec=spec, fetcher=recorder, now=NOW, extractor=FakeExtractor(), cache_dir=tmp_path))
    assert recorder.calls == [("browser", {"robots": True, "timezone": "America/Chicago"})]


def test_a_failed_render_is_reported_and_never_published(project, capsys, monkeypatch):
    args, tmp_path = project
    published = []
    monkeypatch.setattr(cli, "_render", lambda *a, **k: (_ for _ in ()).throw(ValueError("venues/club.ics: rendered 2 events but the file parses to 1")))
    monkeypatch.setattr(cli, "_publish", lambda *a, **k: published.append(1))
    assert cli.main(["run", *args, "--no-llm", "--publish"]) == cli.EXIT_FAILED
    assert "feeds were not written" in capsys.readouterr().err and published == []


# -- second review round ---------------------------------------------------------

def html_runner(site, tmp_path, fake, spec=None):
    spec = spec or make_spec(venue("hall", type="html", url="https://hall.example/shows"))

    def run(step, save=True):
        with site.fetcher() as fetcher:
            states, report = crawl(spec, tmp_path / "state", NOW + step * DAY, fetcher=fetcher, extractor=fake, save=save)
        return states["hall"], report.venues[0]

    return run


def test_a_new_miss_gets_a_fresh_read_even_after_an_old_doubt_used_up_its_own(site, tmp_path):
    near, mid, far = extracted("Near", date="2027-01-05"), extracted("Mid", date="2027-01-06"), extracted("Far", date="2027-03-20")
    later = extracted("Later", date="2027-04-01")
    answers = {1: [near, far], 2: [near, later], 3: [near], 4: [near], 5: [mid], 6: [near, mid]}
    fake = FakeExtractor(lambda n: answers[n])
    run = html_runner(site, tmp_path, fake)
    pages = {0: LISTING, 1: LISTING.replace("8pm", "8:30pm"), 2: LISTING.replace("8pm", "9pm"), 5: LISTING.replace("8pm", "10pm")}
    calls = []
    for step in range(8):
        if step in pages:
            site.add("https://hall.example/shows", pages[step])
        state, report = run(step)
        calls.append(report.llm_calls)
    # Steps 2 and 3 are the two fresh reads "Far" is allowed; step 4 goes back to the cache. At step 5 the
    # page changes and the read overlooks "Near". Step 6 is an unchanged page, yet it is read afresh: the
    # new doubt has an allowance of its own. Without that, the cached answer lacking "Near" would be
    # replayed and "Near" reported gone.
    assert calls == [1, 1, 1, 1, 0, 1, 1, 0]
    near_event = next(e for e in state.events.values() if e.title == "Near")
    assert near_event.listed and near_event.missing_count == 0


def test_a_listing_set_aside_as_broken_is_read_afresh_until_it_is_believed(site, tmp_path):
    shows = [extracted(f"Show {i}", date=f"2027-01-{10 + i:02d}") for i in range(8)]
    fake = FakeExtractor(lambda n: shows if n == 1 else [])
    run = html_runner(site, tmp_path, fake)
    site.add("https://hall.example/shows", LISTING)
    run(0)
    site.add("https://hall.example/shows", LISTING.replace("Page Band plays at 8pm", "No shows are announced at the moment"))
    reports = [run(step)[1] for step in (1, 2, 3, 4, 5)]
    # The page does not change after step 1, so the cache could answer every later step. A replayed answer
    # is no confirmation, though: the three runs it takes to believe an emptied listing are real reads, and
    # so is the one that then confirms the shows gone. Only after that is the cache trusted again.
    assert [r.llm_calls for r in reports] == [1, 1, 1, 1, 0]
    assert [r.status for r in reports] == ["suspect", "suspect", "ok", "ok", "ok"]
    assert any("accepted a listing" in note for note in reports[2].notes)
    assert [r.unlisted for r in reports] == [0, 0, 0, 8, 0]


def test_a_doubtful_listing_that_never_settles_does_not_cost_a_model_call_every_run_for_good(site, tmp_path):
    from test_sources_model import png

    spec = make_spec(venue("hall", type="images", url="https://hall.example/flyers", source={"max_images": 3}))
    shows = [extracted(f"Show {i}", date=f"2027-01-{10 + i:02d}") for i in range(8)]
    fake = FakeExtractor(lambda n: shows if n == 1 else [])
    site.add("https://hall.example/flyers", "<html><body><img src='/a.png'></body></html>")
    site.add("https://hall.example/a.png", png(800, 1200), content_type="image/png")
    site.add("https://hall.example/b.png", png(800, 1200, color=(1, 2, 3)), content_type="image/png")
    site.add("https://hall.example/broken.png", b"not an image", content_type="image/png")
    run = html_runner(site, tmp_path, fake, spec)
    run(0)
    site.add("https://hall.example/flyers", "<html><body><img src='/b.png'></body></html>")
    assert run(1)[1].status == "suspect"  # a new flyer with no shows on it: set aside, to be read again
    # From here on the page also carries an image that cannot be read, so every read is incomplete
    # and the listing can be neither accepted nor cleared.
    site.add("https://hall.example/flyers", "<html><body><img src='/b.png'><img src='/broken.png'></body></html>")
    calls = [run(step)[1].llm_calls for step in range(2, 13)]
    state, report = run(13)
    assert report.status == "suspect" and all(e.listed for e in state.events.values())  # the stored shows are kept
    assert calls == [1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0]  # five fresh reads on that account, then the cache again


def test_a_dry_run_leaves_an_unreadable_state_file_where_it_is(site, tmp_path):
    serve(site)
    path = tmp_path / "state" / "venues" / "club.json"
    path.parent.mkdir(parents=True)
    path.write_text("{ damaged")
    with site.fetcher() as fetcher:
        crawl(two_venue_spec(), tmp_path / "state", NOW, fetcher=fetcher, extractor=FakeExtractor(), save=False)
    assert path.read_text() == "{ damaged" and sorted(p.name for p in path.parent.iterdir()) == ["club.json"]


PAGED = "<html><body><div><h2>Listing</h2><p>{body} and enough further words to count as a readable listing page</p><a class='next' href='{next}'>Next</a></div></body></html>"


def paged_site(site, pages):
    for number in range(1, pages + 1):
        url = "https://hall.example/shows" if number == 1 else f"https://hall.example/shows?page={number}"
        site.add(url, PAGED.format(body=f"Page {number} of the calendar", next=f"/shows?page={number + 1}"))


def test_a_listing_longer_than_the_page_limit_counts_as_complete_only_in_date_order(site, tmp_path):
    spec = make_spec(venue("hall", type="html", url="https://hall.example/shows", source={"pagination": {"next_selector": "a.next", "max_pages": 2}}))
    paged_site(site, 5)
    a, b, c, d = (extracted(title, date=date) for title, date in (("A", "2027-01-05"), ("B", "2027-01-12"), ("C", "2027-01-19"), ("D", "2027-01-26")))
    # In date order: the unread pages can only hold later shows, so B, missing between A and C, is a real miss.
    fake = FakeExtractor(lambda n: {1: [a, b], 2: [c, d], 3: [a], 4: [c, d]}.get(n, [a] if n % 2 else [c, d]))
    run = html_runner(site, tmp_path / "ordered", fake, spec)
    state, report = run(0)
    assert report.pages == 2 and any("continues beyond pagination.max_pages=2" in note for note in report.notes)
    site.add("https://hall.example/shows", PAGED.format(body="Page 1 of the calendar, revised", next="/shows?page=2"))
    state, report = run(1)
    assert next(e for e in state.events.values() if e.title == "B").missing_count == 1
    assert not any("not in date order" in note for note in report.notes)

    # Not in date order (a featured show first): an absent show may just have moved to an unread page.
    fake = FakeExtractor(lambda n: {1: [d, a], 2: [b, c], 3: [d], 4: [b, c]}.get(n, [d] if n % 2 else [b, c]))
    run = html_runner(site, tmp_path / "shuffled", fake, spec)
    site.add("https://hall.example/shows", PAGED.format(body="Page 1 of the calendar", next="/shows?page=2"))
    run(0)
    site.add("https://hall.example/shows", PAGED.format(body="Page 1 of the calendar, revised", next="/shows?page=2"))
    state, report = run(1)
    assert all(e.missing_count == 0 for e in state.events.values())
    assert any("not in date order" in note for note in report.notes)


def test_a_listing_page_that_fails_makes_the_read_partial_instead_of_dropping_its_shows(site, tmp_path):
    def shows(*pairs):
        nodes = [{"@context": "https://schema.org", "@type": "MusicEvent", "name": name, "startDate": f"{date}T20:00:00-05:00", "location": {"@type": "Place", "name": "Hall"}} for name, date in pairs]
        return json.dumps(nodes)

    first = f"<html><body><script type='application/ld+json'>{shows(('Main 8', '2027-01-08'), ('Main 29', '2027-01-29'))}</script><a class='next' href='/shows?page=2'>Next</a></body></html>"
    second = f"<html><body><script type='application/ld+json'>{shows(('Back 9', '2027-01-09'), ('Back 16', '2027-01-16'))}</script></body></html>"
    spec = make_spec(venue("hall", type="jsonld", url="https://hall.example/shows", source={"pagination": {"next_selector": "a.next", "max_pages": 4}}))
    site.add("https://hall.example/shows", first)
    site.add("https://hall.example/shows?page=2", second)

    def run(step):
        with site.fetcher(retries=0) as fetcher:
            states, report = crawl(spec, tmp_path / "state", NOW + step * DAY, fetcher=fetcher, use_llm=False)
        return states["hall"], report.venues[0]

    state, report = run(0)
    assert report.events_read == 4 and report.notes == []
    site.add("https://hall.example/shows?page=2", "down for maintenance", status=503)
    for step in (1, 2, 3):
        state, report = run(step)
        assert report.status == "ok" and report.unlisted == 0
        assert any("next listing page could not be read" in note and "503" in note for note in report.notes)
    assert all(e.listed and e.missing_count == 0 for e in state.events.values())  # the Back Room shows are still on the site


def test_cli_probe_refuses_a_user_agent_that_cannot_be_sent(capsys):
    with pytest.raises(SystemExit) as stopped:
        cli.main(["probe", "https://club.example/", "--user-agent", "Zo\u00eb's crawler"])
    assert stopped.value.code == 2 and "printable ASCII" in capsys.readouterr().err


# -- third review round -----------------------------------------------------------


def test_a_replayed_read_that_looks_broken_gets_a_real_read_the_next_day(site, tmp_path):
    # Ten posters, ten shows; seven posters come down. The three left are cached, so the run that
    # notices is a replay and cannot be counted. The next runs must ask the model again.
    from test_sources_model import png

    posters = [png(800, 1200, color=(n * 20, 5, 5)) for n in range(10)]
    shows = [extracted(f"Show {n}", date=f"2027-01-{10 + n:02d}") for n in range(10)]

    class ByPoster(FakeExtractor):
        def extract_image(self, req, image, media_type, context=""):
            self.events = [shows[posters.index(image)]]
            return super().extract_image(req, image, media_type, context)

    def serve_posters(numbers):
        tags = "".join(f"<img src='/p{n}.png'>" for n in numbers)
        site.add("https://hall.example/flyers", f"<html><body>{tags}</body></html>")

    for n, poster in enumerate(posters):
        site.add(f"https://hall.example/p{n}.png", poster, content_type="image/png")
    spec = make_spec(venue("hall", type="images", url="https://hall.example/flyers"))
    run = html_runner(site, tmp_path, ByPoster(), spec)
    serve_posters(range(10))
    assert run(0)[1].llm_calls == 10
    serve_posters([0, 1, 9])
    calls, statuses, unlisted = [], [], []
    for step in range(1, 7):
        state, report = run(step)
        calls.append(report.llm_calls)
        statuses.append(report.status)
        unlisted.append(report.unlisted)
    assert (calls[0], statuses[0]) == (0, "suspect")  # the replay notices, and settles nothing
    assert calls[1:4] == [3, 3, 3] and statuses[1:4] == ["suspect", "suspect", "ok"]  # three real reads in a row
    assert calls[4:] == [3, 0] and unlisted == [0, 0, 0, 0, 7, 0]  # one more to confirm, then the cache again
    assert sorted(e.title for e in state.events.values() if e.listed) == ["Show 0", "Show 1", "Show 9"]


def test_a_page_with_an_absurd_number_of_events_is_refused(site, tmp_path, monkeypatch):
    from show_aggregator import pipeline

    monkeypatch.setattr(pipeline, "MAX_LISTINGS", 50)
    events = [{"@context": "https://schema.org", "@type": "MusicEvent", "name": f"Show {n}", "startDate": "2027-01-09T20:00:00-05:00"} for n in range(60)]
    site.add("https://hall.example/shows", f"<html><body><script type='application/ld+json'>{json.dumps(events)}</script></body></html>")
    spec = make_spec(venue("hall", type="jsonld", url="https://hall.example/shows"))
    with site.fetcher() as fetcher:
        states, report = crawl(spec, tmp_path / "state", NOW, fetcher=fetcher)
    assert report.venues[0].status == "failed" and "holds 60 events" in report.venues[0].error and not states["hall"].events


def test_matching_a_long_listing_stays_fast_when_its_order_changes():
    import time

    from show_aggregator.models import RawEvent
    from show_aggregator.store import VenueState, merge

    spec = make_spec(venue("hall", type="jsonld", url="https://hall.example/shows"))
    day = dt.date(2027, 1, 9)
    shows = [RawEvent(title=f"Night Number {n:04d}", day=day + dt.timedelta(days=n % 60), start=dt.datetime(2027, 1, 9, 20, tzinfo=dt.timezone.utc) + dt.timedelta(days=n % 60, minutes=n % 7)) for n in range(4000)]
    state = VenueState(venue_id="hall")
    merge(state, shows, spec.venues[0], spec, NOW)
    started = time.monotonic()
    stats = merge(state, list(reversed(shows)), spec.venues[0], spec, NOW + DAY)
    assert stats.unchanged == 4000 and time.monotonic() - started < 5


def test_check_model_reports_missing_credentials_without_a_traceback(project, tmp_path, monkeypatch, capsys):
    args, _ = project
    for name in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE", "ANTHROPIC_CONFIG_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9")  # nothing listens there
    from show_aggregator import pipeline

    monkeypatch.setattr("show_aggregator.modelcheck.make_fetcher", pipeline.make_fetcher)  # the fixture's in-memory one
    code = cli.main(["check-model", "--spec", args[1], "--venue", "club", "--page", "https://hall.example/shows"])
    captured = capsys.readouterr()
    assert "no Claude credentials were found" in captured.out + captured.err and "Traceback" not in captured.out + captured.err
    assert code in (cli.EXIT_OK, cli.EXIT_FAILED)
    # A page that cannot be fetched is one line too, not a traceback.
    code = cli.main(["check-model", "--spec", args[1], "--venue", "club", "--page", "https://hall.example/missing"])
    assert code == cli.EXIT_FAILED and "check-model could not run" in capsys.readouterr().err
