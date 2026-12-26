import datetime as dt
from zoneinfo import ZoneInfo

import pytest

from show_aggregator.clean import chunk_text, html_to_text, plain_text, script_text, shorten
from show_aggregator.models import normalize_title
from show_aggregator.timeutil import UTC, end_after, parse_clock, parse_date, parse_iso

NY = ZoneInfo("America/New_York")


@pytest.mark.parametrize(
    "text, expected",
    [("19:30", (19, 30)), ("7pm", (19, 0)), ("7:30 PM", (19, 30)), ("12am", (0, 0)), ("12:15 pm", (12, 15)), ("noon", (12, 0)), ("midnight", (0, 0)), ("8", None), ("25:00", None), ("", None), (None, None)],
)
def test_parse_clock(text, expected):
    clock = parse_clock(text)
    assert (clock and (clock.hour, clock.minute)) == expected


def test_parse_date_rejects_impossible_dates():
    assert parse_date("2027-02-28") == dt.date(2027, 2, 28)
    assert parse_date("2027-02-30") is None
    assert parse_date("next friday") is None


def test_parse_iso_treats_naive_times_as_venue_local():
    winter = parse_iso("2027-01-09T20:00:00", NY)
    summer = parse_iso("2027-07-09T20:00:00", NY)
    assert winter.astimezone(UTC).hour == 1 and summer.astimezone(UTC).hour == 0
    assert parse_iso("2027-01-09T20:00:00-08:00", NY).astimezone(UTC).hour == 4
    assert parse_iso("2027-01-09", NY) is None  # a bare date carries no time


def test_end_after_ignores_nonsense_end_times():
    start = dt.datetime(2027, 1, 9, 20, 0, tzinfo=NY)
    assert end_after(start, None, 120) == start + dt.timedelta(hours=2)
    assert end_after(start, start, 120) == start + dt.timedelta(hours=2)  # zero-length, as some feeds send
    assert end_after(start, start + dt.timedelta(hours=3), 120) == start + dt.timedelta(hours=3)
    assert end_after(start, start + dt.timedelta(days=3), 120) == start + dt.timedelta(hours=2)


def test_normalize_title_folds_case_accents_and_punctuation():
    assert normalize_title("  Beyoncé & The  “Band”! ") == "beyonce the band"


def test_html_to_text_keeps_structure_links_and_dates_and_drops_chrome():
    html = """<html><head><title>x</title><script>var a = 1;</script></head><body>
      <nav><a href="/about">About</a></nav>
      <div class="list"><h2>Fri Jan 9</h2>
        <p><a href="/shows/band">The Band</a> <time datetime="2027-01-09T20:00">8pm</time></p>
        <img src="/p.jpg" alt="Poster for The Band"></div>
      <footer>Copyright</footer></body></html>"""
    text = html_to_text(html, "https://club.example/shows")
    assert "## Fri Jan 9" in text
    assert "[The Band](https://club.example/shows/band)" in text
    assert "2027-01-09T20:00" in text
    assert "Poster for The Band" in text
    assert "About" not in text and "Copyright" not in text and "var a" not in text


def test_html_to_text_can_be_scoped_to_a_selector():
    html = "<body><div id='a'>keep this</div><div id='b'>drop this</div></body>"
    assert html_to_text(html, "https://x.example/", "#a") == "keep this"
    # A selector that matches nothing falls back to the whole page rather than to silence.
    assert "drop this" in html_to_text(html, "https://x.example/", "#missing")


def test_chunk_text_never_drops_text():
    text = "\n".join(f"line {i} " + "x" * 40 for i in range(200))
    chunks = chunk_text(text, 1000)
    assert len(chunks) > 5 and all(len(c) <= 1000 for c in chunks)
    assert "\n".join(chunks).split("\n") == text.split("\n")
    assert chunk_text("short", 1000) == ["short"]


def test_script_text_returns_only_matching_inline_scripts():
    html = "<script>var events = [{title: 'A', postID: '1'}];</script><script>analytics()</script><script src='x.js'></script>"
    text = script_text(html, "postID")
    assert "postID" in text and "analytics" not in text


def test_plain_text_and_shorten():
    assert plain_text("<p>Doors at 7 &amp; show at 8</p><p>[Tickets](https://t.example/x) here</p>") == "Doors at 7 & show at 8 Tickets here"
    assert plain_text("") is None
    long = "First sentence here. " * 40
    cut = shorten(long, 100)
    assert len(cut) <= 100 and cut.endswith(".")
    assert shorten("short") == "short"


def test_neighbouring_inline_elements_do_not_run_together():
    from show_aggregator.clean import html_to_text

    html = "<div><span>January 1</span><span>8 PM</span><b>The</b><i>Band</i></div><p>Doors<em>7</em>pm</p>"
    assert html_to_text(html, "https://club.example/") == "January 1 8 PM The Band\nDoors 7 pm"


def test_script_data_keeps_repeated_short_lines_and_drops_repeated_blocks():
    from show_aggregator.clean import SCRIPT_CUT_NOTE, script_text

    record = '{"postID": 3, "title": "' + "A long record that the page repeats once per calendar view " * 4 + '"}'
    script = "var events = [\n{\n\"postID\": 1,\n\"time\": \"8:00 PM\"\n},\n{\n\"postID\": 2,\n\"time\": \"8:00 PM\"\n},\n" + record + ",\n" + record + "\n];"
    text = script_text(f"<html><body><script>{script}</script></body></html>", "postID")
    assert text.count('"time": "8:00 PM"') == 2 and text.count("\n},\n") == 2  # fields of separate records survive
    assert text.count("A long record") == 4  # the duplicated block appears once (the phrase is in it four times)
    cut = script_text(f"<html><body><script>{script}</script></body></html>", "postID", limit=60)
    assert cut.endswith(SCRIPT_CUT_NOTE)


def test_a_very_long_line_is_cut_between_records():
    from show_aggregator.clean import chunk_text

    line = ",".join('{"id": %d, "title": "Show number %d"}' % (i, i) for i in range(400))
    chunks = chunk_text(line, 1000)
    assert "".join(chunks) == line and len(chunks) > 10
    assert all(chunk.endswith("},") for chunk in chunks[:-1]) and all(len(chunk) <= 1000 for chunk in chunks)
    assert chunk_text("x" * 2500, 1000) == ["x" * 1000, "x" * 1000, "x" * 500]  # nothing to cut at: still nothing is lost


# -- second review round ---------------------------------------------------------

def test_inline_elements_inside_a_word_do_not_split_it():
    from show_aggregator.clean import html_to_text

    def text(html):
        return html_to_text(html, "https://club.example/")

    assert text("<p>Kikagaku<wbr>Moyo with Super<wbr>organism</p>") == "KikagakuMoyo with Superorganism"
    assert text("<p>https://tix.example/<wbr>events/<wbr>12345</p>") == "https://tix.example/events/12345"
    assert text("<h2><span class='cap'>T</span>he Weakerthans</h2>") == "## The Weakerthans"
    assert text("<p><span>J</span><span>eremy Pelt has become a star</span></p>") == "Jeremy Pelt has become a star"
    assert text("<p><span>1</span><span>8</span> <span>January</span> <span>2027</span></p>") == "18 January 2027"
    assert text("<p>8<sup>th</sup> of <b>J</b>anuary, <em>The</em> <strong>Band</strong>! (<em>sold out</em>) $<b>20</b>.</p>") == "8th of January, The Band! (sold out) $20."
    # "A" and "I" are words by themselves, and two neighbouring pieces of text stay apart.
    assert text("<p><span>A</span><span>night of jazz</span></p>") == "A night of jazz"
    assert text("<div><span>Band A</span><span>$20</span><span>21+</span></div>") == "Band A $20 21+"
    assert text("<div>Jan 5<span>8pm</span> Band Name<span>with Opener</span></div>") == "Jan 5 8pm Band Name with Opener"


def test_text_on_either_side_of_a_dropped_element_stays_apart():
    from show_aggregator.clean import html_to_text

    html = "<p>Doors<i aria-hidden='true' class='icon-clock'></i>7pm<svg><path d='M0 0'/></svg>Show<img src='/dot.png' alt=''>8pm<span hidden>x</span>$15<script>var a = 1;</script>21+</p>"
    assert html_to_text(html, "https://club.example/") == "Doors 7pm Show 8pm $15 21+"


def test_a_long_line_of_nested_records_is_cut_between_whole_records():
    import json

    from show_aggregator.clean import chunk_text

    records = [{"title": f"Show {i}", "image": {"url": f"https://club.example/i/{i}.jpg", "size": {"w": 800, "h": 600}}, "note": 'brace } and " quote in text', "start": f"2027-01-{i % 28 + 1:02d}T20:00:00"} for i in range(120)]
    line = "[" + json.dumps(records, separators=(",", ":"))[1:-1] + "]"
    pieces = chunk_text(line, 2000)
    assert "".join(pieces) == line and all(len(piece) <= 2000 for piece in pieces) and len(pieces) > 5
    for piece in pieces:
        assert all("title" in record and "start" in record for record in json.loads("[" + piece.strip("[],") + "]"))
    prose = "word " * 2000
    assert "".join(chunk_text(prose, 300)) == prose  # text that is not data is still cut at a word, and nothing is lost


# -- data records in page scripts -----------------------------------------

def _streaming_page(rows: list[str], cuts: list[int]) -> str:
    """A page that sends ``rows`` the way Next.js does: one stream, cut into scripts at ``cuts``."""
    import json

    stream = "".join(row + "\n" for row in rows)
    pieces = [stream[a:b] for a, b in zip([0, *cuts], [*cuts, len(stream)])]
    scripts = "".join(f"<script>self.__next_f.push({json.dumps([1, piece])})</script>" for piece in pieces)
    return f"<html><body><h1>Shows</h1><script>(self.__next_f=self.__next_f||[]).push([0])</script>{scripts}</body></html>"


def test_script_records_read_the_same_however_a_page_streams_its_data():
    import json

    from show_aggregator.clean import script_records

    late = '{"title":"Late Band","startsAt":"2027-01-09T01:00:00.000Z","price":"$$25","info":"%s","art":{"ref":"image-1"}}'
    early = '{"startsAt":"2027-01-08T01:00:00.000Z","title":"Early Band","room":null,"info":"$undefined"}'
    one = _streaming_page(['1:I[77,["chunk.js"],"Calendar"]', '2:T19,Doors say 7" sharp {really', '3:["$","$L1",null,{"shows":[' + late % "$2" + "," + early + "]}]", '4:{"again":[' + early + "]}"], [40, 95, 180])
    two = _streaming_page(['7:{"again":[' + early + "]}", '8:I[77,["chunk.js"],"Calendar"]', '9:["$","$L8",null,{"shows":[' + late % "$a" + "," + early + "]}]", 'a:T19,Doors say 7" sharp {really'], [13, 150])
    text = script_records(one, "startsAt")
    assert text == script_records(two, "startsAt")  # another order, other cuts, other row numbers
    rows = [json.loads(line) for line in text.splitlines()]
    assert [row["title"] for row in rows] == ["Early Band", "Late Band"]  # in order of the field, each once
    assert rows[1] == {"title": "Late Band", "startsAt": "2027-01-09T01:00:00.000Z", "price": "$25", "art": {"ref": "image-1"}}
    assert "info" not in rows[0]  # the stream's own markers are not data
    assert script_records(one, "doorsAt") == ""


def test_script_records_are_found_in_plain_json_scripts_too():
    import json

    from show_aggregator.clean import script_records

    html = (
        '<script type="application/json">{"props":{"note":"7\\" vinyl }","events":['
        '{"id":2,"start":"2027-02-02","price":"$29","venue":{"start":"n/a","name":"Club"}},'
        '{"id":1,"start":"2027-02-01","price":"$15"}]}}</script>'
        "<script>var settings = {start: 'soon', \"start\": broken};</script><script src='app.js'></script>"
    )
    rows = [json.loads(line) for line in script_records(html, "start").splitlines()]
    assert [row["id"] for row in rows] == [1, 2]
    assert rows[1]["price"] == "$29" and rows[1]["venue"] == {"start": "n/a", "name": "Club"}  # whole, not also on its own


def test_script_records_stop_at_the_limit_and_on_a_page_built_to_be_slow():
    import time

    from show_aggregator.clean import SCRIPT_CUT_NOTE, script_records

    many = ",".join('{"n":%d,"when":"2027-01-%02d"}' % (i, i % 28 + 1) for i in range(400))
    cut = script_records(f"<script>[{many}]</script>", "when", limit=500)
    assert cut.endswith(SCRIPT_CUT_NOTE) and 5 < len(cut.splitlines()) < 30
    started = time.monotonic()
    for filler in ("{" * 200_000, "x" * 200_000, '{"a":[' * 150 + "1" * 200_000):
        slow = script_records("<script>" + filler + '"when":1,' * 50_000 + "</script>", "when")
        assert slow == SCRIPT_CUT_NOTE
    assert time.monotonic() - started < 10


def test_script_records_put_times_that_name_an_offset_on_the_venues_clock():
    import json
    from zoneinfo import ZoneInfo

    from show_aggregator.clean import script_records

    html = (
        '<script type="application/json">[{"startsAt":"2027-01-01T01:00:00.000Z","endsAt":"2027-01-01T04:30:00Z","doors":{"at":"2026-12-31T19:00:00-05:00"},'
        '"posted":"2026-12-01","note":"see 2027-01-01T01:00:00Z for details","plain":"2027-01-01T01:00:00"},'
        '{"startsAt":"2027-07-04T00:00:00+0000","endsAt":"not yet"}]</script>'
    )
    winter, summer = [json.loads(line) for line in script_records(html, "startsAt", zone=ZoneInfo("America/New_York")).splitlines()]
    assert (winter["startsAt"], winter["endsAt"], winter["doors"]) == ("2026-12-31T20:00:00", "2026-12-31T23:30:00", {"at": "2026-12-31T19:00:00"})
    assert (winter["posted"], winter["plain"], winter["note"]) == ("2026-12-01", "2027-01-01T01:00:00", "see 2027-01-01T01:00:00Z for details")
    assert (summer["startsAt"], summer["endsAt"]) == ("2027-07-03T20:00:00", "not yet")  # four hours in summer
    as_written = [json.loads(line) for line in script_records(html, "startsAt", zone=ZoneInfo("America/New_York"), drop_offsets=True).splitlines()]
    assert [row["startsAt"] for row in as_written] == ["2027-01-01T01:00:00", "2027-07-04T00:00:00"]
    assert '"2027-01-01T01:00:00.000Z"' in script_records(html, "startsAt")  # untouched unless asked

