"""Opt-in live check: how well does each model tier read a venue's page?

For a venue that also has a structured feed, the feed is the answer key. The
venue's human-facing page is given to each tier and the result is scored
against the feed, so the cheapest tier that reads the page well can be chosen
on evidence. Every tier costs real API usage.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from . import sources
from .clean import html_to_text
from .extract import ExtractionError, ExtractionRequest, Extractor
from .models import RawEvent
from .pipeline import make_fetcher
from .sources import RunContext
from .sources.modelread import dedupe, to_raw
from .spec import Spec, Venue
from .store import similarity
from .timeutil import UTC

MATCH_THRESHOLD = 0.6


@dataclass
class TierScore:
    tier: str
    model: str
    extracted: int = 0
    truth: int = 0
    matched: int = 0
    timed_pairs: int = 0
    times_equal: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    seconds: float = 0.0
    error: str | None = None

    @property
    def precision(self) -> float | None:
        return self.matched / self.extracted if self.extracted else None

    @property
    def recall(self) -> float | None:
        return self.matched / self.truth if self.truth else None

    @property
    def time_accuracy(self) -> float | None:
        return self.times_equal / self.timed_pairs if self.timed_pairs else None


def score(extracted: list[RawEvent], truth: list[RawEvent]) -> tuple[int, int, int, int]:
    """Match extracted events to the answer key by day and title.

    Only the part of the answer key the page could have shown is counted: a
    page listing three weeks is not penalized for a feed that runs six months.
    Returns (truth in range, matched, pairs with both times, pairs with equal times).
    """
    if not extracted:
        return len(truth), 0, 0, 0
    last_day = max(e.day for e in extracted)
    first_day = min(e.day for e in extracted)
    in_range = [t for t in truth if first_day <= t.day <= last_day]
    remaining = list(in_range)
    matched = timed = equal = 0
    for event in extracted:
        candidates = [t for t in remaining if t.day == event.day]
        if not candidates:
            continue
        best = max(candidates, key=lambda t: (similarity(t.title, event.title), t.start == event.start))
        if similarity(best.title, event.title) < MATCH_THRESHOLD:
            continue
        remaining.remove(best)
        matched += 1
        if best.start is not None and event.start is not None:
            timed += 1
            equal += best.start == event.start
    return len(in_range), matched, timed, equal


def check_model(spec: Spec, venue: Venue, page_url: str, tiers: list[str], *, use_browser: bool = False) -> list[TierScore]:
    if venue.source.needs_model:
        raise ValueError(f"{venue.id} has no structured source to score against (its type is {venue.source.type})")
    now = datetime.now(UTC).replace(microsecond=0)
    tz = spec.timezone_of(venue)
    scores: list[TierScore] = []
    with make_fetcher(spec) as fetcher:
        ctx = RunContext(spec=spec, fetcher=fetcher, now=now)
        truth = sources.collect(venue, ctx).events
        page = fetcher.fetch(page_url, "browser" if use_browser else "http", robots=spec.robots_of(venue), timezone=str(tz))
        text = html_to_text(page.markup, page.url)
    today = ctx.today(venue)
    truth = [t for t in truth if t.day >= today]
    for tier in tiers:
        extractor = Extractor(spec.llm)
        result = TierScore(tier=tier, model=spec.llm.model_id(tier))
        request = ExtractionRequest(
            venue_name=venue.name, timezone=str(tz), today=today, source_url=page.url, tier=tier, effort=spec.effort_of(venue)
        )
        started = time.monotonic()
        try:
            extracted = extractor.extract_text(request, text)
            events = dedupe([raw for item in extracted.events if (raw := to_raw(item, tz, text)) is not None])
            events = [e for e in events if today <= e.day <= today + timedelta(days=spec.defaults.horizon_days)]
            result.extracted = len(events)
            result.truth, result.matched, result.timed_pairs, result.times_equal = score(events, truth)
        except ExtractionError as exc:
            result.error = str(exc)
        result.seconds = round(time.monotonic() - started, 1)
        result.input_tokens = extractor.usage.input_tokens
        result.output_tokens = extractor.usage.output_tokens
        result.cost_usd = extractor.usage.cost_usd
        scores.append(result)
    return scores


def _pct(value: float | None) -> str:
    return "-" if value is None else f"{value * 100:.0f}%"


def format_scores(scores: list[TierScore]) -> str:
    rows = [("tier", "model", "read", "in feed", "matched", "precision", "recall", "times right", "tokens in/out", "cost", "secs")]
    for s in scores:
        rows.append(
            (s.tier, s.model, str(s.extracted), str(s.truth), str(s.matched), _pct(s.precision), _pct(s.recall),
             _pct(s.time_accuracy), f"{s.input_tokens}/{s.output_tokens}", f"${s.cost_usd:.4f}", str(s.seconds))
        )
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    lines = ["  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip() for row in rows]
    for s in scores:
        if s.error:
            lines.append(f"{s.tier}: FAILED - {s.error}")
    lines.append("")
    lines.append("precision: share of events the model read that the feed confirms. recall: share of the feed's events,")
    lines.append("within the dates the page covers, that the model found. times right: matched events with the same start time.")
    return "\n".join(lines)
