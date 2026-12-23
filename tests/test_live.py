"""Opt-in checks against the real internet and the real Claude API.

Run with ``pytest -m live``. They are skipped by default, cost a few cents,
and need ANTHROPIC_API_KEY for the model checks.
"""

import os
from pathlib import Path

import pytest

from show_aggregator.spec import load_spec

pytestmark = pytest.mark.live
SPEC = Path(__file__).resolve().parent.parent / "venues.yaml"


def test_a_structured_venue_reads_live():
    from datetime import datetime

    from show_aggregator import sources
    from show_aggregator.pipeline import make_fetcher
    from show_aggregator.sources import RunContext
    from show_aggregator.timeutil import UTC

    spec = load_spec(SPEC)
    venue = next(v for v in spec.venues if v.enabled and v.source.type == "tribe")
    with make_fetcher(spec) as fetcher:
        result = sources.collect(venue, RunContext(spec=spec, fetcher=fetcher, now=datetime.now(UTC)))
    assert result.events, f"{venue.id} returned no events"


@pytest.mark.skipif(not os.environ.get("ANTHROPIC_API_KEY"), reason="ANTHROPIC_API_KEY is not set")
def test_the_default_model_reads_a_listing_page_about_as_well_as_the_feed():
    from show_aggregator.modelcheck import check_model

    spec = load_spec(SPEC)
    venue = spec.venue("rockwell")
    scores = check_model(spec, venue, "https://therockwell.org/calendar/", ["haiku"])
    score = scores[0]
    assert score.error is None, score.error
    assert score.precision is not None and score.precision >= 0.8
    assert score.recall is not None and score.recall >= 0.8
