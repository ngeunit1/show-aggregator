"""The sources that read a page or a flyer with a model, using a stand-in extractor."""

import datetime as dt
import json
import io
from zoneinfo import ZoneInfo

import pytest
from PIL import Image

from show_aggregator import sources
from show_aggregator.extract import ExtractedEvent, ExtractedEvents, Usage
from show_aggregator.sources import RunContext, SourceError
from show_aggregator.sources.images import _from_srcset, find_images, prepare_image
from show_aggregator.sources.modelread import to_raw
from show_aggregator.fetch import FetchError, Page

from conftest import NOW, make_spec, venue

NY = ZoneInfo("America/New_York")


def extracted(title="The Band", date="2027-01-09", **extra) -> ExtractedEvent:
    base = dict(title=title, date=date, start_time="20:00", starts_after_midnight=False, doors_time=None, end_date=None, end_time=None, price=None, url=None, ticket_url=None, description=None, category="music", age=None, room=None, status="scheduled")
    return ExtractedEvent(**{**base, **extra})


class FakeExtractor:
    """Returns canned events and records what it was shown."""

    def __init__(self, events=None, notes=None):
        self.events = events if events is not None else [extracted()]
        self.notes = notes
        self.texts: list[str] = []
        self.images: list[tuple[bytes, str, str]] = []
        self.requests = []
        self.usage = Usage()
        self.unavailable = None

    def _result(self, req):
        self.requests.append(req)
        self.usage.add(Usage(calls=1, input_tokens=100, output_tokens=10, cost_usd=0.001))
        events = self.events(len(self.requests)) if callable(self.events) else self.events
        return ExtractedEvents(events=events, notes=self.notes)

    def extract_text(self, req, text):
        self.texts.append(text)
        return self._result(req)

    def extract_image(self, req, image, media_type, context=""):
        self.images.append((image, media_type, context))
        return self._result(req)


def collect(spec, site, extractor, tmp_path=None, venue_id=None):
    target = spec.venue(venue_id) if venue_id else spec.venues[0]
    with site.fetcher() as fetcher:
        ctx = RunContext(spec=spec, fetcher=fetcher, now=NOW, extractor=extractor, cache_dir=tmp_path)
        return sources.collect(target, ctx)


LISTING = "<html><body><nav>Menu</nav><div id='shows'><h2>Saturday January 9</h2><p><a href='/shows/band'>The Band</a> 8pm $15 with a long enough description to count as a listing</p></div></body></html>"


def test_html_source_gives_the_model_cleaned_text_and_converts_its_answer(site, tmp_path):
    site.add("https://club.example/shows", LISTING)
    spec = make_spec(venue(type="html", url="https://club.example/shows", source={"model": "sonnet", "effort": "high", "hints": "Ignore the bar menu"}))
    fake = FakeExtractor([extracted(url="https://club.example/shows/band", ticket_url="https://made-up.example/tickets", doors_time="19:00", price="$15")])
    result = collect(spec, site, fake, tmp_path)
    assert "## Saturday January 9" in fake.texts[0] and "Menu" not in fake.texts[0]
    request = fake.requests[0]
    assert (request.tier, request.effort, request.hints, request.today) == ("sonnet", "high", "Ignore the bar menu", dt.date(2026, 12, 22))
    event = result.events[0]
    assert event.start == dt.datetime(2027, 1, 9, 20, 0, tzinfo=NY) and event.doors == dt.datetime(2027, 1, 9, 19, 0, tzinfo=NY)
    assert event.url == "https://club.example/shows/band"
    assert event.ticket_url is None  # a link that is not in the page is not published
    assert (result.llm_calls, result.cache_hits) == (1, 0)


def test_an_unchanged_page_is_served_from_the_cache(site, tmp_path):
    site.add("https://club.example/shows", LISTING)
    spec = make_spec(venue(type="html", url="https://club.example/shows"))
    fake = FakeExtractor()
    first = collect(spec, site, fake, tmp_path)
    second = collect(spec, site, fake, tmp_path)
    assert (first.llm_calls, second.llm_calls, second.cache_hits) == (1, 0, 1)
    assert len(fake.texts) == 1 and [e.title for e in second.events] == ["The Band"]
    site.add("https://club.example/shows", LISTING.replace("8pm", "9pm"))
    third = collect(spec, site, fake, tmp_path)
    assert third.llm_calls == 1  # the page changed, so it is read again


def test_changing_the_model_or_hints_invalidates_the_cache(site, tmp_path):
    site.add("https://club.example/shows", LISTING)
    fake = FakeExtractor()
    collect(make_spec(venue(type="html", url="https://club.example/shows")), site, fake, tmp_path)
    collect(make_spec(venue(type="html", url="https://club.example/shows", source={"model": "opus"})), site, fake, tmp_path)
    collect(make_spec(venue(type="html", url="https://club.example/shows", source={"hints": "new"})), site, fake, tmp_path)
    assert len(fake.texts) == 3


def test_events_with_impossible_or_implausible_dates_are_dropped_with_a_note(site, tmp_path):
    site.add("https://club.example/shows", LISTING)
    spec = make_spec(venue(type="html", url="https://club.example/shows"))
    fake = FakeExtractor([extracted("Good"), extracted("Wrong year", date="2025-01-09"), extracted("Too far", date="2029-01-09"), extracted("Nonsense", date="2027-02-31"), extracted("Good")])
    result = collect(spec, site, fake, tmp_path)
    assert [e.title for e in result.events] == ["Good"]
    assert any("2 extracted event(s) fell outside" in note for note in result.notes)


def test_pagination_by_next_link_stays_on_the_site(site, tmp_path):
    def page(n, next_href):
        return f"<html><body><div>Page {n}: a listing with enough text to be worth reading, show number {n} at 8pm on January {n}</div><a class='next' href='{next_href}'>Next</a></body></html>"

    site.add("https://club.example/shows", page(1, "/shows/page/2"))
    site.add("https://club.example/shows/page/2", page(2, "https://evil.example/page/3"))
    spec = make_spec(venue(type="html", url="https://club.example/shows", source={"pagination": {"next_selector": "a.next", "max_pages": 5}}))
    fake = FakeExtractor(lambda n: [extracted(f"Show {n}", date=f"2027-01-0{n}")])
    result = collect(spec, site, fake, tmp_path)
    assert result.pages == 2 and [e.title for e in result.events] == ["Show 1", "Show 2"]
    assert not any("evil.example" in url for url in site.urls())


def test_pagination_by_template_stops_at_an_empty_page(site, tmp_path):
    body = "<html><body><div>A listing with enough text to be worth reading: page {n}, a show at 8pm on some January night</div></body></html>"
    site.add("https://club.example/list?page=0", body.format(n=0))
    site.add("https://club.example/list?page=1", body.format(n=1))
    site.add("https://club.example/list?page=2", "")
    site.add("https://club.example/list?page=3", "")
    site.add("https://club.example/list?page=4", body.format(n=4))
    spec = make_spec(venue(type="html", url="https://club.example/list?page=0", source={"pagination": {"url_template": "https://club.example/list?page={page}", "start": 1, "max_pages": 6}}))
    result = collect(spec, site, FakeExtractor(), tmp_path)
    assert result.pages == 2 and not result.partial
    assert "https://club.example/list?page=4" not in site.urls()  # two empty pages in a row: the listing has ended


def test_a_page_with_no_readable_text_is_an_error_that_suggests_the_browser(site, tmp_path):
    site.add("https://club.example/shows", "<html><body><div id='app'></div><script>render()</script></body></html>")
    spec = make_spec(venue(type="html", url="https://club.example/shows"))
    with pytest.raises(SourceError, match="fetch: browser"):
        collect(spec, site, FakeExtractor(), tmp_path)


def test_inline_script_data_can_be_included(site, tmp_path):
    html = "<html><body><h1>Live Music</h1><script>var events = [{title: 'Script Band', postID: '9', start: '2027-01-09T20:00:00'}];</script><script>track()</script></body></html>"
    site.add("https://club.example/shows", html)
    spec = make_spec(venue(type="html", url="https://club.example/shows", source={"include_scripts": "postID"}))
    fake = FakeExtractor()
    collect(spec, site, fake, tmp_path)
    assert "Script Band" in fake.texts[0] and "track()" not in fake.texts[0]



def test_data_records_are_read_once_however_the_page_sends_them(site, tmp_path):
    def page(order: list[int], offset: int) -> str:
        shows = ['{"title":"Band %d","startsAt":"2027-01-0%dT01:00:00.000Z","info":"$%x"}' % (n, n, n + offset) for n in order]
        scripts = "".join(f"<script>self.__next_f.push({json.dumps([1, f'{n + offset:x}:[{show}]' + chr(10)])})</script>" for n, show in zip(order, shows))
        return f"<html><body><h1>Shows</h1>{scripts}<script>track()</script></body></html>"

    spec = make_spec(venue(type="html", url="https://club.example/shows", source={"script_records": "startsAt"}))
    fake = FakeExtractor()
    site.add("https://club.example/shows", page([1, 2, 3], 16))
    first = collect(spec, site, fake, tmp_path)
    site.add("https://club.example/shows", page([3, 1, 2], 40))
    second = collect(spec, site, fake, tmp_path)
    assert (first.llm_calls, second.llm_calls, second.cache_hits) == (1, 0, 1)
    assert fake.texts[0].index("Band 1") < fake.texts[0].index("Band 2") < fake.texts[0].index("Band 3")
    assert "track()" not in fake.texts[0] and "__next_f" not in fake.texts[0]
    assert '"startsAt":"2027-01-01T20:00:00"' in fake.texts[0] and "T01:00" not in fake.texts[0]  # on the venue's clock
    labelled = make_spec(venue(type="html", url="https://club.example/shows", source={"script_records": "startsAt", "assume_local_time": True}))
    other = FakeExtractor()
    collect(labelled, site, other, tmp_path)
    assert '"startsAt":"2027-01-02T01:00:00"' in other.texts[0]  # the site's digits, its offset dropped
    site.add("https://club.example/shows", page([1, 2, 3, 4], 16))
    assert collect(spec, site, fake, tmp_path).llm_calls == 1  # a show was added, so it is read again


def test_model_read_venues_fail_clearly_when_the_model_is_off(site):
    site.add("https://club.example/shows", LISTING)
    spec = make_spec(venue(type="html", url="https://club.example/shows"))
    with pytest.raises(SourceError, match="model use is switched off"):
        collect(spec, site, None)


# -- conversion ----------------------------------------------------------

def test_to_raw_times():
    assert to_raw(extracted(start_time=None, doors_time="19:00"), NY).start.hour == 19  # doors stand in for a missing start
    assert to_raw(extracted(start_time="20:00", doors_time="21:00"), NY).doors is None  # doors after the show make no sense
    late = to_raw(extracted(start_time="22:00", end_time="01:00"), NY)
    assert late.end - late.start == dt.timedelta(hours=3)
    all_day = to_raw(extracted(start_time=None, end_date="2027-01-11"), NY)
    assert all_day.all_day and all_day.end_day == dt.date(2027, 1, 11)
    assert to_raw(extracted(date="January 9"), NY) is None
    assert to_raw(extracted(category="other"), NY).categories == []


def test_to_raw_never_trusts_a_link_the_page_does_not_contain():
    text = "see https://club.example/shows/band for details"
    kept = to_raw(extracted(url="https://club.example/shows/band", ticket_url="javascript:alert(1)"), NY, text)
    assert kept.url == "https://club.example/shows/band" and kept.ticket_url is None
    assert to_raw(extracted(url="https://club.example/shows/other"), NY, text).url is None


# -- images --------------------------------------------------------------

def png(width, height, color=(200, 30, 30)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), color).save(buffer, format="PNG")
    return buffer.getvalue()


def test_prepare_image_passes_good_images_through_and_shrinks_huge_ones():
    small, poster, huge = png(100, 100), png(800, 1200), png(3000, 4200)
    assert prepare_image(small, 400) is None
    assert prepare_image(poster, 400) == (poster, "image/png")
    data, media_type = prepare_image(huge, 400)
    with Image.open(io.BytesIO(data)) as shrunk:
        assert max(shrunk.size) == 2576 and media_type in ("image/jpeg", "image/png")


def test_find_images_prefers_full_size_and_skips_chrome():
    html = """<html><body>
      <img src="/img/logo.png" width="600">
      <img src="/img/tiny.jpg" width="50" height="50">
      <a href="/img/full-poster.jpg"><img src="/img/thumb-poster.jpg"></a>
      <img srcset="/img/a-400.jpg 400w, /img/a-1600.jpg 1600w" src="/img/a-400.jpg" alt="January shows">
      <img src="/img/icon.svg"></body></html>"""
    spec = make_spec(venue(type="images", url="https://club.example/"))
    page = Page(url="https://club.example/", status=200, content_type="text/html", body=html.encode())
    assert [ref.url for ref in find_images(page, spec.venues[0])] == ["https://club.example/img/full-poster.jpg", "https://club.example/img/a-1600.jpg"]


def test_images_source_reads_flyers_once_and_caches_by_content(site, tmp_path):
    site.add("https://club.example/", "<html><body><p>January at the club</p><img src='/flyer.png' alt='January shows'><img src='/dot.png'><img src='/broken.png'></body></html>")
    site.add("https://club.example/flyer.png", png(800, 1200), content_type="image/png")
    site.add("https://club.example/dot.png", png(10, 10), content_type="image/png")
    site.add("https://club.example/broken.png", b"not an image at all", content_type="image/png")
    spec = make_spec(venue(type="images", url="https://club.example/"))
    fake = FakeExtractor([extracted(url="https://flyer-link.example/")])
    result = collect(spec, site, fake, tmp_path)
    assert len(fake.images) == 1 and fake.images[0][1] == "image/png"
    assert [e.title for e in result.events] == ["The Band"] and result.events[0].url is None
    assert any("unreadable" in note for note in result.notes)
    assert result.partial  # a flyer could not be read, so shows missing from this result are not "gone"
    again = collect(spec, site, fake, tmp_path)
    assert (again.llm_calls, again.cache_hits) == (0, 1) and len(fake.images) == 1


def test_images_source_respects_max_images_and_reports_the_rest(site, tmp_path):
    tags = "".join(f"<img src='/f{i}.png'>" for i in range(4))
    site.add("https://club.example/", f"<html><body>{tags}</body></html>")
    for i in range(4):
        site.add(f"https://club.example/f{i}.png", png(800, 1200, (i * 40, 10, 10)), content_type="image/png")
    spec = make_spec(venue(type="images", url="https://club.example/", source={"max_images": 2}))
    fake = FakeExtractor(lambda n: [extracted(f"Show {n}", date=f"2027-01-0{n}")])
    result = collect(spec, site, fake, tmp_path)
    assert len(fake.images) == 2 and any("2 image(s) beyond max_images=2" in note for note in result.notes)
    assert result.partial


def test_images_source_errors_when_nothing_looks_like_a_flyer(site, tmp_path):
    site.add("https://club.example/", "<html><body><p>No pictures here</p></body></html>")
    spec = make_spec(venue(type="images", url="https://club.example/"))
    with pytest.raises(SourceError, match="no images matched"):
        collect(spec, site, FakeExtractor(), tmp_path)


# -- fixes from review ---------------------------------------------------

def test_a_fresh_read_ignores_the_cache_and_replaces_it(site, tmp_path):
    site.add("https://club.example/shows", LISTING)
    spec = make_spec(venue(type="html", url="https://club.example/shows"))
    fake = FakeExtractor(lambda n: [extracted(f"Answer {n}")])
    with site.fetcher() as fetcher:
        ctx = RunContext(spec=spec, fetcher=fetcher, now=NOW, extractor=fake, cache_dir=tmp_path)
        assert [e.title for e in sources.collect(spec.venues[0], ctx).events] == ["Answer 1"]
        assert sources.collect(spec.venues[0], ctx).cache_hits == 1
        ctx.fresh_read = True  # the pipeline sets this when a show is in doubt
        again = sources.collect(spec.venues[0], ctx)
        assert (again.llm_calls, again.cache_hits) == (1, 0) and [e.title for e in again.events] == ["Answer 2"]
        ctx.fresh_read = False
        assert [e.title for e in sources.collect(spec.venues[0], ctx).events] == ["Answer 2"]


def test_a_dry_run_reads_the_cache_without_writing_it(site, tmp_path):
    site.add("https://club.example/shows", LISTING)
    spec = make_spec(venue(type="html", url="https://club.example/shows"))
    with site.fetcher() as fetcher:
        ctx = RunContext(spec=spec, fetcher=fetcher, now=NOW, extractor=FakeExtractor(), cache_dir=tmp_path / "cache", save_cache=False)
        assert sources.collect(spec.venues[0], ctx).llm_calls == 1
    assert not (tmp_path / "cache").exists()


def test_a_show_after_midnight_lands_on_the_night_it_belongs_to():
    late = to_raw(extracted(start_time="00:30", doors_time="23:00"), NY, "")
    assert late.day == dt.date(2027, 1, 9)  # filed under Saturday, as the venue lists it
    assert late.start == dt.datetime(2027, 1, 10, 0, 30, tzinfo=NY) and late.doors == dt.datetime(2027, 1, 9, 23, 0, tzinfo=NY)
    # Doors after the start with no midnight in between is a misread: the doors time is dropped.
    odd = to_raw(extracted(start_time="19:00", doors_time="20:00"), NY, "")
    assert odd.start == dt.datetime(2027, 1, 9, 19, 0, tzinfo=NY) and odd.doors is None


def test_links_written_json_escaped_in_script_data_are_recognised():
    data = 'var events = [{"title": "The Band", "link": "https:\\/\\/club.example\\/shows\\/band"}];'
    kept = to_raw(extracted(url="https://club.example/shows/band", ticket_url="https://club.example/shows/other"), NY, data)
    assert kept.url == "https://club.example/shows/band" and kept.ticket_url is None


def test_script_data_too_long_to_read_in_full_makes_the_read_partial(site, tmp_path):
    rows = "\n".join('{"postID": %d, "title": "Show number %d", "pad": "%s"},' % (i, i, "x" * 180) for i in range(11_000))
    site.add("https://club.example/shows", f"<html><body><h1>Live Music</h1><script>var events = [\n{rows}\n];</script></body></html>")
    spec = make_spec(venue(type="html", url="https://club.example/shows", source={"include_scripts": "postID"}))
    fake = FakeExtractor()
    result = collect(spec, site, fake, tmp_path)
    assert result.partial and any("too long to read in full" in note for note in result.notes)
    assert "Show number 0" in fake.texts[0] and "Show number 10999" not in fake.texts[0]


def test_srcset_urls_may_contain_commas():
    cdn = "https://cdn.example/a.jpg?resize=400,300 400w, https://cdn.example/a.jpg?resize=1200,900 1200w"
    assert _from_srcset(cdn) == "https://cdn.example/a.jpg?resize=1200,900"
    assert _from_srcset("small.jpg 1x,large.jpg 2x") == "large.jpg"
    assert _from_srcset("only.jpg") == "only.jpg" and _from_srcset("") is None and _from_srcset(None) is None


def test_an_image_that_declares_a_huge_canvas_is_refused_before_decoding():
    import struct
    import zlib

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    # A few dozen bytes that claim to be a 9000 x 9000 image.
    bomb = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 9000, 9000, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(b"\x00" * 64)) + chunk(b"IEND", b"")
    with pytest.raises(ValueError, match="too large to decode"):
        prepare_image(bomb, 500)


def test_small_images_do_not_let_a_page_run_up_unlimited_downloads(site, tmp_path):
    tags = "".join(f"<img src='/dot{i}.png'>" for i in range(30)) + "<img src='/flyer.png'>"
    site.add("https://club.example/", f"<html><body>{tags}</body></html>")
    for i in range(30):
        site.add(f"https://club.example/dot{i}.png", png(10, 10), content_type="image/png")
    site.add("https://club.example/flyer.png", png(800, 1200), content_type="image/png")
    spec = make_spec(venue(type="images", url="https://club.example/", source={"max_images": 2}))
    with pytest.raises(SourceError, match="none of the first 6 images on the page could be used as a flyer .* and 25 more were not checked"):
        collect(spec, site, FakeExtractor(), tmp_path)
    assert sum(url.endswith(".png") for url in site.urls()) == 6  # three downloads per image allowed, then it stops


# -- second review round ---------------------------------------------------------

def test_a_late_show_is_moved_to_the_next_morning_only_when_the_listing_files_it_under_the_night_before():
    # "Saturday January 9: DJ set, 12:30am", with no doors time to go by. The model says which night it is.
    late = to_raw(extracted(start_time="00:30", starts_after_midnight=True), NY, "")
    assert late.day == dt.date(2027, 1, 9) and late.start == dt.datetime(2027, 1, 10, 0, 30, tzinfo=NY)
    exact = to_raw(extracted(start_time="00:30", starts_after_midnight=False), NY, "")  # the listing's date is the real one
    assert exact.start == dt.datetime(2027, 1, 9, 0, 30, tzinfo=NY)
    # The flag means nothing for an evening start, whatever the model put in it.
    assert to_raw(extracted(start_time="20:00", starts_after_midnight=True), NY, "").start == dt.datetime(2027, 1, 9, 20, 0, tzinfo=NY)
    # Evening doors still settle it when the model did not say.
    assert to_raw(extracted(start_time="00:30", doors_time="23:00"), NY, "").start == dt.datetime(2027, 1, 10, 0, 30, tzinfo=NY)
    both_late = to_raw(extracted(start_time="01:00", doors_time="00:15", end_time="04:00", starts_after_midnight=True), NY, "")
    assert (both_late.doors, both_late.start, both_late.end) == tuple(dt.datetime(2027, 1, 10, h, m, tzinfo=NY) for h, m in ((0, 15), (1, 0), (4, 0)))
    across_dst = to_raw(extracted(date="2027-03-13", start_time="02:30", starts_after_midnight=True), dt.timezone.utc, "")
    assert across_dst.start == dt.datetime(2027, 3, 14, 2, 30, tzinfo=dt.timezone.utc)


def test_a_link_the_model_copied_in_its_escaped_form_is_published_plain():
    data = 'var events = [{"title": "The Band", "link": "https:\\/\\/club.example\\/shows\\/band"}];'
    assert "https:\\/\\/club.example" in data
    kept = to_raw(extracted(url="https:\\/\\/club.example\\/shows\\/band", ticket_url="https:\\/\\/club.example\\/shows\\/other"), NY, data)
    assert kept.url == "https://club.example/shows/band" and kept.ticket_url is None


def test_a_run_of_several_weeks_keeps_the_end_date_the_model_read(site, tmp_path):
    from show_aggregator.store import VenueState, merge

    site.add("https://club.example/shows", LISTING)
    spec = make_spec(venue(type="html", url="https://club.example/shows"))
    fake = FakeExtractor([extracted("Winter Exhibition", start_time=None, end_date="2027-02-24"), extracted("Forever", date="2027-01-10", start_time=None, end_date="9999-12-31")])
    result = collect(spec, site, fake, tmp_path)
    state = VenueState(venue_id="club")
    merge(state, result.events, spec.venues[0], spec, NOW)
    assert {e.title: e.end_day for e in state.events.values()} == {"Winter Exhibition": dt.date(2027, 2, 24), "Forever": None}


def flyer_page(site, order):
    """A page whose images are small dots ("d") and real flyers ("F"), in the given order, none declaring a size."""
    tags = []
    for index, kind in enumerate(order):
        name = f"/{'flyer' if kind == 'F' else 'dot'}{index}.png"
        tags.append(f"<img src='{name}'>")
        site.add(f"https://club.example{name}", png(800, 1200, color=(index, 30, 30)) if kind == "F" else png(10, 10), content_type="image/png")
    site.add("https://club.example/", f"<html><body>{''.join(tags)}</body></html>")


def test_flyers_past_the_download_allowance_are_reported_as_unchecked_not_as_too_small(site, tmp_path):
    spec = make_spec(venue(type="images", url="https://club.example/", source={"max_images": 4}))
    flyer_page(site, "FF" + "d" * 14 + "FFF")  # two flyers, then enough small images to use up the 12 downloads
    result = collect(spec, site, FakeExtractor(), tmp_path)
    assert result.partial and result.llm_calls == 2
    assert result.notes == ["stopped after 12 image downloads; 7 image(s) were not checked: narrow image_selector or content_selector to the flyers, or raise max_images"]


def test_reaching_max_images_is_still_reported_as_that(site, tmp_path):
    spec = make_spec(venue(type="images", url="https://club.example/", source={"max_images": 2}))
    flyer_page(site, "FFFF")
    result = collect(spec, site, FakeExtractor(), tmp_path)
    assert result.partial and result.notes == ["2 image(s) beyond max_images=2 were not read"]


def test_check_model_reads_the_page_the_way_the_venue_is_configured(monkeypatch):
    from show_aggregator import modelcheck

    calls = []

    class Recorder:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, url, **kwargs):
            body = json.dumps({"events": [{"id": 1, "title": "The Band", "start_date": "2027-01-09 20:00:00", "end_date": "2027-01-09 22:00:00"}]})
            return Page(url=url, status=200, content_type="application/json", body=body.encode())

        def fetch(self, url, mode="http", options=None, **kwargs):
            calls.append((url, mode, kwargs))
            return Page(url=url, status=200, content_type="text/html", body=LISTING.encode(), rendered=mode == "browser")

    class Model(FakeExtractor):
        def __init__(self, settings):
            super().__init__()

    monkeypatch.setattr(modelcheck, "make_fetcher", lambda spec: Recorder())
    monkeypatch.setattr(modelcheck, "Extractor", Model)
    spec = make_spec(venue(type="tribe", url="https://club.example", timezone="America/Chicago", source={"respect_robots": False}))
    scores = modelcheck.check_model(spec, spec.venues[0], "https://club.example/shows", ["haiku"], use_browser=True)
    assert len(scores) == 1
    # The venue's own robots.txt setting and time zone apply to this page as they do on a normal run.
    assert calls == [("https://club.example/shows", "browser", {"robots": False, "timezone": "America/Chicago"})]


# -- third review round -----------------------------------------------------------

LONG = "with a long enough description of the night to count as a listing page for the model to read"


def test_a_listing_page_that_loads_without_its_list_makes_the_read_partial(site, tmp_path):
    site.add("https://club.example/main", f"<html><body><h2>Saturday January 9</h2><p>The Band 8pm {LONG}</p></body></html>")
    site.add("https://club.example/back", "<html><body><div id='widget'></div></body></html>")  # the list did not render
    spec = make_spec(venue(type="html", url="https://club.example/main", source={"urls": ["https://club.example/main", "https://club.example/back"]}))
    result = collect(spec, site, FakeExtractor(), tmp_path)
    assert result.partial and [e.title for e in result.events] == ["The Band"]
    assert result.notes == ["1 listing page(s) had almost no readable text and were skipped: https://club.example/back"]


def test_a_numbered_listing_ends_at_its_first_page_without_text(site, tmp_path):
    for number, title in ((0, "First"), (1, "Second")):
        site.add(f"https://club.example/list?page={number}", f"<html><body><p>{title} Band 8pm {LONG}</p></body></html>")
    site.add("https://club.example/list?page=2", "<html><body><ul id='events'></ul></body></html>")  # past the end: an empty shell
    source = {"pagination": {"url_template": "https://club.example/list?page={page}", "start": 1, "max_pages": 5}}
    spec = make_spec(venue(type="html", url="https://club.example/list?page=0", source=source))
    fake = FakeExtractor()
    result = collect(spec, site, fake, tmp_path)
    assert (result.pages, len(fake.texts), result.partial, result.cut_short, result.notes) == (2, 2, False, False, [])
    assert site.urls()[-1] == "https://club.example/list?page=3"  # one page more is asked for, to tell an end from a gap


def test_a_numbered_page_that_loads_without_its_list_is_a_gap_not_the_end(site, tmp_path):
    for number, title in ((0, "First"), (1, "Second"), (3, "Fourth")):
        site.add(f"https://club.example/list?page={number}", f"<html><body><p>{title} Band 8pm {LONG}</p></body></html>")
    site.add("https://club.example/list?page=2", "<html><body><ul id='events'></ul></body></html>")  # did not fill in this time
    source = {"pagination": {"url_template": "https://club.example/list?page={page}", "start": 1, "max_pages": 6}}
    spec = make_spec(venue(type="html", url="https://club.example/list?page=0", source=source))
    fake = FakeExtractor()
    result = collect(spec, site, fake, tmp_path)
    assert (result.pages, len(fake.texts), result.partial) == (3, 3, True)  # the page after the gap is read
    assert result.notes == ["listing page 2 came back without its list, though the page after it has one"]


def test_the_text_next_to_an_image_is_worked_out_only_for_images_that_are_read(site, tmp_path, monkeypatch):
    import time

    from show_aggregator.sources import images

    tiles = "".join(f"<img src='/poster-{n}.png'><span>Poster number {n} of the archive</span>" for n in range(800))
    page = Page(url="https://club.example/", status=200, content_type="text/html; charset=utf-8", body=f"<html><body><div>{tiles}</div></body></html>".encode())
    spec = make_spec(venue(type="images", url="https://club.example/", source={"max_images": 2}))
    described = []
    real = images._context
    monkeypatch.setattr(images, "_context", lambda img, base: described.append(img.get("src")) or real(img, base))
    started = time.monotonic()
    refs = find_images(page, spec.venues[0])
    assert len(refs) == 800 and described == [] and time.monotonic() - started < 2
    assert "Poster number 0" in refs[0].context and described == ["/poster-0.png"]
    assert refs[0].context and described == ["/poster-0.png"]  # worked out once


def test_refused_image_addresses_count_towards_the_download_allowance(site, tmp_path):
    asked = []

    def resolver(host):
        asked.append(host)
        return ["10.0.0.5"] if host.startswith("internal") else ["93.184.216.34"]

    tags = "".join(f"<img src='https://internal-{n}.example/poster.png'>" for n in range(40))
    site.add("https://club.example/", f"<html><body>{tags}<img src='/flyer.png'></body></html>")
    site.add("https://club.example/flyer.png", png(800, 1200), content_type="image/png")
    spec = make_spec(venue(type="images", url="https://club.example/", source={"max_images": 2}))
    with site.fetcher(resolver=resolver) as fetcher:
        ctx = RunContext(spec=spec, fetcher=fetcher, now=NOW, extractor=FakeExtractor(), cache_dir=tmp_path)
        with pytest.raises(SourceError, match="none of the first 6 images .* and 35 more were not checked"):
            sources.collect(spec.venues[0], ctx)
    assert len([host for host in asked if host.startswith("internal")]) == 6  # max_images * 3, not all 40


# -- a calendar posted as one image a month -----------------------------------


def test_a_dated_image_address_is_read_for_this_month_and_the_next(site, tmp_path):
    # NOW is in December 2026: the December and January calendars exist, February's is not posted yet.
    site.add("https://club.example/calendars/2026-12.png", png(1200, 800), content_type="image/png")
    site.add("https://club.example/calendars/2027-01.png", png(1200, 800, color=(30, 30, 200)), content_type="image/png")
    site.add("https://club.example/calendars/2027-02.png", "<html>not here</html>", status=404)
    source = {"months_ahead": 2}
    spec = make_spec(venue(type="images", url="https://club.example/calendars/{year}-{month}.png", source=source))
    fake = FakeExtractor()
    result = collect(spec, site, fake, tmp_path)
    assert (result.pages, result.llm_calls, result.partial, result.notes) == (2, 2, False, [])
    assert [context for _, _, context in fake.images] == [
        "image address: https://club.example/calendars/2026-12.png",  # the model is told which month it is looking at
        "image address: https://club.example/calendars/2027-01.png",
    ]
    assert site.urls().count("https://club.example/calendars/2027-01.png") == 1  # the image is not fetched a second time
    again = collect(spec, site, fake, tmp_path)
    assert (again.llm_calls, again.cache_hits) == (0, 2)


def test_this_months_calendar_has_to_exist_but_a_later_one_that_errors_makes_the_read_partial(site, tmp_path):
    spec = make_spec(venue(type="images", url="https://club.example/calendars/{year}-{month}.png", source={"months_ahead": 1}))
    site.add("https://club.example/calendars/2026-12.png", "<html>gone</html>", status=404)
    with pytest.raises(FetchError):
        collect(spec, site, FakeExtractor(), tmp_path)
    site.add("https://club.example/calendars/2026-12.png", png(1200, 800), content_type="image/png")
    site.add("https://club.example/calendars/2027-01.png", "busy", status=503)
    with site.fetcher(retries=0) as fetcher:
        ctx = RunContext(spec=spec, fetcher=fetcher, now=NOW, extractor=FakeExtractor(), cache_dir=tmp_path)
        result = sources.collect(spec.venues[0], ctx)
    assert result.partial and any("later month" in note for note in result.notes)
