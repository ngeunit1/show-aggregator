import pytest

from show_aggregator.spec import SpecError, parse_spec

from conftest import make_spec, venue


def test_minimal_spec_gets_defaults():
    spec = make_spec()
    assert spec.defaults.model == "haiku"
    assert spec.llm.model_id("haiku") == "claude-haiku-5-5"
    assert spec.llm.model_id("sonnet") == "claude-sonnet-5-6"
    assert spec.llm.model_id("opus") == "claude-opus-5-6"
    assert spec.venues[0].source.urls == ["https://club.example"]
    assert spec.region_of("rivertown") == "metro"


def test_model_tier_and_effort_can_be_raised_per_venue():
    spec = make_spec(venue("a", type="html"), venue("b", type="html", source={"model": "opus", "effort": "high"}))
    assert (spec.tier_of(spec.venue("a")), spec.effort_of(spec.venue("a"))) == ("haiku", "medium")
    assert (spec.tier_of(spec.venue("b")), spec.effort_of(spec.venue("b"))) == ("opus", "high")
    assert spec.venue("b").source.needs_model and not make_spec().venues[0].source.needs_model


def test_model_id_can_be_overridden():
    spec = make_spec(llm={"models": {"haiku": "claude-haiku-4-5"}})
    assert spec.llm.model_id("haiku") == "claude-haiku-4-5"


def test_filters_merge_defaults_with_venue():
    spec = make_spec(venue(filters={"exclude_title": ["bingo"]}), defaults={"filters": {"exclude_title": ["karaoke"]}})
    assert spec.filters_of(spec.venues[0]).exclude_title == ["karaoke", "bingo"]


def test_ical_feeds_skip_robots_and_venues_can_override():
    spec = make_spec(
        venue("feed", type="ical", url="https://a.example/cal.ics"),
        venue("page", type="html"),
        venue("opted", type="html", source={"respect_robots": False}),
    )
    assert spec.robots_of(spec.venue("feed")) is False
    assert spec.robots_of(spec.venue("page")) is True
    assert spec.robots_of(spec.venue("opted")) is False


@pytest.mark.parametrize(
    "bad, message",
    [
        ({"venues": [venue(city="nowhere")]}, "no region defines"),
        ({"venues": [venue("a"), venue("a")]}, "duplicate venue id"),
        ({"venues": [venue("Bad_ID")]}, "lowercase"),
        ({"venues": [venue(type="rss")]}, "source.type"),
        ({"venues": [venue(url="ftp://club.example")]}, "http"),
        ({"venues": [venue(filters={"exclude_title": ["("]})]}, "exclude_title"),
        ({"venues": [venue(timezone="Mars/Olympus")]}, "timezone"),
        ({"venues": [venue(source={"fetch": "browser"})]}, "plain http"),
        ({"venues": [venue(type="html", source={"pagination": {"url_template": "https://x.example/p"}})]}, "{page}"),
        ({"venues": [venue(surprise=True)]}, "surprise"),
        ({"defaults": {"model": "gpt"}}, "defaults.model"),
    ],
)
def test_invalid_specs_are_rejected_with_a_located_message(bad, message):
    data = {
        "regions": {"metro": {"name": "Metro", "cities": {"rivertown": {"name": "Rivertown"}}}},
        "venues": [venue()],
        **bad,
    }
    with pytest.raises(SpecError) as raised:
        parse_spec(data)
    assert message in str(raised.value)


def test_top_level_must_be_a_mapping():
    with pytest.raises(SpecError):
        parse_spec(["not", "a", "mapping"])


def test_repository_spec_is_valid():
    from pathlib import Path

    from show_aggregator.spec import load_spec

    spec = load_spec(Path(__file__).resolve().parent.parent / "venues.yaml")
    enabled = [v for v in spec.venues if v.enabled]
    assert len(enabled) >= 10
    assert {v.city for v in enabled} <= {"somerville", "cambridge", "boston", "medford"}


def test_the_user_agent_must_be_sendable():
    import pytest as _pytest
    from show_aggregator.spec import SpecError

    assert make_spec(defaults={"user_agent": "  my-feeds/1.0 (+https://example.org/about)  "}).defaults.user_agent == "my-feeds/1.0 (+https://example.org/about)"
    for bad in ("café-bot/1.0", "", "(no product name)", "bot\r\nX-Injected: 1"):
        with _pytest.raises(SpecError, match="user_agent"):
            make_spec(defaults={"user_agent": bad})
