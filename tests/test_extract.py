"""The model call path, exercised through the real Anthropic SDK against a fake API."""

import datetime as dt
import json

import anthropic
import httpx2
import pytest

from show_aggregator.extract import ExtractedEvents, ExtractionCache, ExtractionError, ExtractionRequest, ExtractionUnavailable, Extractor, content_key, estimate_cost
from show_aggregator.spec import LLMSettings

from conftest import NOW


def event(title="Test Band", date="2027-01-09", **extra):
    base = {"title": title, "date": date, "start_time": "20:00", "starts_after_midnight": False, "doors_time": None, "end_date": None, "end_time": None, "price": "$15", "url": None, "ticket_url": None, "description": None, "category": "music", "age": None, "room": None, "status": "scheduled"}
    return {**base, **extra}


def stream(payload, *, model, stop_reason="end_turn", input_tokens=1000, output_tokens=100):
    text = payload if isinstance(payload, str) else json.dumps(payload)
    events = [
        {"type": "message_start", "message": {"id": "msg_1", "type": "message", "role": "assistant", "model": model, "content": [], "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": input_tokens, "output_tokens": 1}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text[: len(text) // 2]}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text[len(text) // 2 :]}},
        {"type": "content_block_stop", "index": 0},
        {"type": "message_delta", "delta": {"stop_reason": stop_reason, "stop_sequence": None}, "usage": {"output_tokens": output_tokens}},
        {"type": "message_stop"},
    ]
    body = "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events).encode()
    return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body)


class FakeAPI:
    def __init__(self, respond=None):
        self.calls: list[dict] = []
        self.headers: list[dict] = []
        self.respond = respond or (lambda body, n: stream({"events": [event()], "notes": None}, model=body["model"]))

    def __call__(self, request):
        body = json.loads(request.content)
        self.calls.append(body)
        self.headers.append(dict(request.headers))
        return self.respond(body, len(self.calls))

    def extractor(self, **settings) -> Extractor:
        client = anthropic.Anthropic(api_key="test-key", http_client=httpx2.Client(transport=httpx2.MockTransport(self)), max_retries=0)
        return Extractor(LLMSettings(**settings), client=client)


def request(tier="haiku", **extra):
    return ExtractionRequest(venue_name="The Club", timezone="America/New_York", today=dt.date(2026, 12, 22), source_url="https://club.example/shows", tier=tier, effort="medium", **extra)


def user_text(body):
    return "".join(block["text"] for block in body["messages"][0]["content"] if block["type"] == "text")


def test_text_extraction_sends_a_schema_constrained_request_and_parses_the_reply():
    api = FakeAPI()
    extractor = api.extractor()
    result = extractor.extract_text(request(hints="Shows are in the right column"), "Jan 9 - Test Band - 8pm - $15")
    assert [(e.title, e.date, e.start_time) for e in result.events] == [("Test Band", "2027-01-09", "20:00")]
    body = api.calls[0]
    assert body["model"] == "claude-haiku-5-5" and body["stream"] is True
    assert body["output_config"]["effort"] == "medium" and body["output_config"]["format"]["type"] == "json_schema"
    assert "tools" not in body  # the reader has no tools: page content cannot make it act
    assert "untrusted" in body["system"].lower()
    text = user_text(body)
    assert "Venue: The Club" in text and "Tuesday, December 22, 2026" in text and "America/New_York" in text
    assert "Shows are in the right column" in text and "<listing>\nJan 9 - Test Band - 8pm - $15\n</listing>" in text
    assert "fallbacks" not in body and "anthropic-beta" not in api.headers[0]
    assert extractor.usage.calls == 1 and extractor.usage.input_tokens == 1000 and extractor.usage.output_tokens == 100
    assert extractor.usage.cost_usd == pytest.approx(1000 * 0.10 / 1e6 + 100 * 0.50 / 1e6)


@pytest.mark.parametrize("tier, model", [("sonnet", "claude-sonnet-5-6"), ("opus", "claude-opus-5-6")])
def test_higher_tiers_enable_server_side_refusal_fallback(tier, model):
    api = FakeAPI()
    api.extractor().extract_text(request(tier), "listing text")
    assert api.calls[0]["model"] == model and api.calls[0]["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in api.headers[0]["anthropic-beta"]
    off = FakeAPI()
    off.extractor(refusal_fallback=False).extract_text(request(tier), "listing text")
    assert "fallbacks" not in off.calls[0] and "anthropic-beta" not in off.headers[0]


def test_image_extraction_sends_the_image_before_the_text():
    api = FakeAPI()
    api.extractor().extract_image(request(), b"\x89PNG fake bytes", "image/png", context="Poster for January")
    blocks = api.calls[0]["messages"][0]["content"]
    assert [b["type"] for b in blocks] == ["image", "text"]
    assert blocks[0]["source"]["media_type"] == "image/png" and blocks[0]["source"]["type"] == "base64"
    assert "Poster for January" in blocks[1]["text"]


def test_long_pages_are_split_not_truncated():
    api = FakeAPI()
    text = "\n".join(f"Jan {i % 28 + 1} - Act number {i} - 8pm" for i in range(900))
    result = api.extractor(max_chars_per_call=5000).extract_text(request(), text)
    assert len(api.calls) > 3 and len(result.events) == len(api.calls)
    sent = "\n".join(user_text(body).split("<listing>\n")[1].split("\n</listing>")[0] for body in api.calls)
    assert sent.split("\n") == text.split("\n")
    first, second = user_text(api.calls[0]), user_text(api.calls[1])
    assert "one piece of a longer page" in first and "<preceding_context>\n" not in first
    # Later pieces carry the lines just before them, so a show under a heading that fell in the
    # previous piece can still be dated. The context is marked off and is not part of the listing.
    context = second.split("<preceding_context>\n")[1].split("\n</preceding_context>")[0]
    assert context and first.split("<listing>\n")[1].split("\n</listing>")[0].endswith(context)


def test_a_cut_off_reply_makes_the_page_be_read_in_halves():
    def respond(body, n):
        if n == 1:
            return stream('{"events": [{"title": "Cut', model=body["model"], stop_reason="max_tokens")
        return stream({"events": [event(f"Half {n}")], "notes": None}, model=body["model"])

    api = FakeAPI(respond)
    text = "\n".join(f"line {i} of the listing with some padding text" for i in range(100))
    result = api.extractor().extract_text(request(), text)
    assert [e.title for e in result.events] == ["Half 2", "Half 3"]
    halves = [user_text(body).split("<listing>\n")[1].split("\n</listing>")[0] for body in api.calls[1:]]
    assert "\n".join(halves) == text


@pytest.mark.parametrize("stop_reason, message", [("refusal", "declined"), ("schema_enforcement_failed", "stopped early")])
def test_other_stop_reasons_are_errors_not_empty_results(stop_reason, message):
    api = FakeAPI(lambda body, n: stream("", model=body["model"], stop_reason=stop_reason))
    with pytest.raises(ExtractionError, match=message):
        api.extractor().extract_text(request(), "listing")


def test_a_reply_that_does_not_fit_the_schema_is_an_error():
    api = FakeAPI(lambda body, n: stream({"events": [{"title": "No date"}]}, model=body["model"]))
    with pytest.raises(ExtractionError):
        api.extractor().extract_text(request(), "listing")


def error(status, kind, message):
    return httpx2.Response(status, json={"type": "error", "error": {"type": kind, "message": message}})


@pytest.mark.parametrize(
    "response, fatal",
    [
        (error(401, "authentication_error", "invalid x-api-key"), True),
        (error(403, "permission_error", "not allowed"), True),
        (error(400, "invalid_request_error", "Your credit balance is too low to access the Anthropic API."), True),
        (error(400, "invalid_request_error", "something else is wrong"), False),
        (error(404, "not_found_error", "model: nope"), False),
        (error(429, "rate_limit_error", "slow down"), False),
        (error(529, "overloaded_error", "overloaded"), False),
    ],
)
def test_api_errors_become_extraction_errors_and_fatal_ones_stop_the_run(response, fatal):
    api = FakeAPI(lambda body, n: response)
    extractor = api.extractor()
    with pytest.raises(ExtractionError) as raised:
        extractor.extract_text(request(), "listing")
    assert isinstance(raised.value, ExtractionUnavailable) is fatal
    if fatal:
        with pytest.raises(ExtractionUnavailable):
            extractor.extract_text(request(), "listing again")
        assert len(api.calls) == 1  # nothing further is sent once credentials or credits are known bad
    assert "test-key" not in str(raised.value)


def test_missing_credentials_are_reported_without_a_request(monkeypatch):
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", "/nonexistent")
    monkeypatch.setenv("HOME", "/nonexistent")
    extractor = Extractor(LLMSettings())
    with pytest.raises(ExtractionError):
        extractor.extract_text(request(), "listing")


def test_the_per_run_budget_stops_further_calls():
    api = FakeAPI(lambda body, n: stream({"events": [], "notes": None}, model=body["model"], input_tokens=2_000_000, output_tokens=1000))
    extractor = api.extractor(max_cost_usd_per_run=0.5)
    extractor.extract_text(request(), "page one")  # 2M input tokens at the long-prompt rate: $1.00
    assert extractor.usage.cost_usd > 0.5
    with pytest.raises(ExtractionUnavailable, match="budget"):
        extractor.extract_text(request(), "page two")
    assert len(api.calls) == 1


def test_cost_estimates():
    assert estimate_cost("claude-haiku-5-5", 50_000, 10_000) == pytest.approx(0.005 + 0.005)
    assert estimate_cost("claude-haiku-5-5", 200_000, 10_000) == pytest.approx(0.1 + 0.025)  # long-prompt rate
    assert estimate_cost("claude-sonnet-5-6", 1_000_000, 100_000) == pytest.approx(2.0 + 1.0)
    assert estimate_cost("some-future-model", 10, 10) is None


def test_unpriced_models_are_counted_not_guessed():
    api = FakeAPI()
    extractor = api.extractor(models={"haiku": "claude-haiku-9"})
    extractor.extract_text(request(), "listing")
    assert api.calls[0]["model"] == "claude-haiku-9"
    # No price on file: counted at a ceiling rate, never as free, so the run's budget still holds.
    assert extractor.usage.unpriced_calls == 1 and extractor.usage.cost_usd == pytest.approx(1000 * 10 / 1e6 + 100 * 50 / 1e6)
    capped = api.extractor(models={"haiku": "claude-haiku-9"}, max_cost_usd_per_run=0.02)
    capped.extract_text(request(), "listing")
    capped.extract_text(request(), "listing")
    with pytest.raises(ExtractionUnavailable, match="budget"):
        capped.extract_text(request(), "listing")


def test_cache_round_trip_expiry_and_pruning(tmp_path):
    path = tmp_path / "cache" / "club.json"
    result = ExtractedEvents.model_validate({"events": [event()], "notes": None})
    cache = ExtractionCache.load(path, 7, NOW)
    key = content_key("text", "v1", "page text")
    assert cache.get(key) is None
    cache.put(key, result)
    cache.put("stale", result)
    cache.save()
    later = ExtractionCache.load(path, 7, NOW + dt.timedelta(days=6))
    assert later.get(key).events[0].title == "Test Band"
    later.save()
    expired = ExtractionCache.load(path, 7, NOW + dt.timedelta(days=8))
    assert expired.get(key) is None  # older than cache_days: read again
    much_later = ExtractionCache.load(path, 7, NOW + dt.timedelta(days=21))
    much_later.put("fresh", result)
    much_later.save()
    assert set(json.loads(path.read_text())["entries"]) == {"fresh"}  # unused entries are pruned


def test_content_key_separates_its_parts():
    assert content_key("ab", "c") != content_key("a", "bc")
    assert content_key("a", b"b") == content_key("a", "b")


def test_a_cut_off_reply_passes_context_to_the_second_half():
    lines = [f"Jan {i % 28 + 1} - Act number {i} - 8pm" for i in range(200)]

    def respond(body, n):
        if n == 1:
            return stream('{"events": [', model=body["model"], stop_reason="max_tokens")
        return stream({"events": [event()], "notes": None}, model=body["model"])

    api = FakeAPI(respond)
    api.extractor().extract_text(request(), "\n".join(lines))
    halves = [user_text(body) for body in api.calls[1:]]
    assert len(halves) == 2 and "<preceding_context>\n" not in halves[0]
    assert "<preceding_context>\n" in halves[1] and lines[99] in halves[1].split("<listing>\n")[0]


def test_a_read_only_cache_is_used_but_never_written(tmp_path):
    path = tmp_path / "cache" / "club.json"
    cache = ExtractionCache.load(path, 7, NOW)
    cache.put("k", ExtractedEvents(events=[], notes="empty"))
    cache.save()
    before = path.read_bytes()
    dry = ExtractionCache.load(path, 7, NOW, read_only=True)
    assert dry.get("k").notes == "empty"
    dry.put("other", ExtractedEvents(events=[], notes=None))
    dry.save()
    assert path.read_bytes() == before


# -- second review round ---------------------------------------------------------

def test_the_reply_schema_asks_the_model_which_night_a_late_show_belongs_to():
    from show_aggregator.extract import OUTPUT_SCHEMA, SYSTEM_PROMPT

    item = OUTPUT_SCHEMA["properties"]["events"]["items"]
    item = OUTPUT_SCHEMA.get("$defs", {}).get(item.get("$ref", "").rsplit("/", 1)[-1], item)
    assert item["properties"]["starts_after_midnight"]["type"] == "boolean" and "starts_after_midnight" in item["required"]
    assert "starts_after_midnight" in SYSTEM_PROMPT


def cut_off_when(too_big):
    """A stand-in API whose reply is cut off whenever the listing it is shown holds too much."""
    def respond(body, n):
        listing = user_text(body).split("<listing>\n", 1)[1]
        if too_big(listing):
            return stream('{"events": [', model=body["model"], stop_reason="max_tokens")
        return stream({"events": [event(f"Piece {n}")], "notes": None}, model=body["model"])

    return respond


def test_page_data_on_one_long_line_can_still_be_read_in_smaller_pieces():
    records = [{"title": f"Show {i}", "image": {"url": f"https://club.example/i/{i}.jpg"}, "start": f"2027-01-{i % 28 + 1:02d}T20:00:00"} for i in range(400)]
    line = json.dumps(records, separators=(",", ":"))
    text = f"## Calendar\nvar events = {line};"
    api = FakeAPI(cut_off_when(lambda listing: listing.count('"title"') > 150))
    result = api.extractor().extract_text(request(), text)
    listings = [user_text(body).split("<listing>\n", 1)[1].rsplit("\n</listing>", 1)[0] for body in api.calls]
    read = [listing for listing in listings if listing.count('"title"') <= 150]
    assert len(result.events) == len(read) >= 3
    assert sum(listing.count('"title"') for listing in read) == 400  # every record reached the model once
    for listing in read:
        if '"title"' in listing:
            body = listing.split("var events = ")[-1].strip("[];,")
            assert json.loads(f"[{body}]")  # each piece is whole records: no cut inside a nested object


def test_a_later_piece_is_told_the_heading_it_falls_under_however_far_back_that_is():
    from show_aggregator.extract import CONTEXT_CHARS

    days = []
    for day in range(1, 7):
        shows = "\n".join(f"{hour}pm: Act {day}-{hour} " + "with a long blurb about the band and its many members " * 7 for hour in range(1, 13))
        days.append(f"# JANUARY 2027\n## THURSDAY JANUARY {day}\n### Main Room\n{shows}")
    text = "\n".join(days)
    api = FakeAPI()
    api.extractor(max_chars_per_call=6000).extract_text(request(), text)
    beyond_the_tail = 0
    for body in api.calls[1:]:
        sent = user_text(body)
        context, listing = sent.split("<preceding_context>\n", 1)[1].split("\n</preceding_context>\n<listing>\n", 1)
        first = listing.split("\n", 1)[0]
        if first.startswith("#"):
            continue  # the piece opens with its own heading
        day = first.split("Act ", 1)[1].split("-", 1)[0]
        heading = f"## THURSDAY JANUARY {day}"
        assert heading in context and "# JANUARY 2027" in context and "### Main Room" in context
        assert f"## THURSDAY JANUARY {int(day) + 1}\n" not in context  # and no heading from further down
        beyond_the_tail += text.index(first) - text.index(heading) > CONTEXT_CHARS
    assert beyond_the_tail >= 1  # at least one heading was further back than the text carried over


def test_halving_a_cut_off_piece_keeps_the_heading_too():
    shows = "\n".join(f"{hour}pm: Act {hour} " + "with a long blurb about the band and its many members " * 7 for hour in range(1, 13))
    text = f"## SATURDAY JANUARY 9\n{shows}"
    api = FakeAPI(cut_off_when(lambda listing: len(listing) > 3500))
    api.extractor().extract_text(request(), text)
    later = [user_text(body) for body in api.calls if "<preceding_context>\n" in user_text(body)]
    assert later and all("## SATURDAY JANUARY 9" in sent.split("<listing>\n")[0] for sent in later)


def test_no_credentials_at_all_stops_model_use_with_a_plain_message(monkeypatch, tmp_path):
    # With neither a key nor a sign-in the SDK builds its client anyway and fails at the first request.
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE", "ANTHROPIC_CONFIG_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")  # what copying .env.example leaves
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9")  # nothing listens there
    extractor = Extractor(LLMSettings())
    with pytest.raises(ExtractionUnavailable, match="no Claude credentials were found"):
        extractor.extract_text(request(), "listing")
    assert extractor.unavailable and "ANTHROPIC_API_KEY" in extractor.unavailable
    with pytest.raises(ExtractionUnavailable):  # and no further venue tries
        extractor.extract_text(request(), "another listing")
