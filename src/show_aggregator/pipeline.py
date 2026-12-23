"""One run: crawl each venue, merge into the store, and report what happened.

A venue that fails keeps its last good data. One venue's failure never stops
the others.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from . import sources
from .extract import ExtractionError, ExtractionUnavailable, Extractor
from .fetch import FetchError, Fetcher
from .sources import RunContext, SourceError
from .spec import Spec, Venue
from .store import MAX_LISTINGS, MAX_STORED, SUSPECT_FRESH_READS, VenueState, in_doubt, load_state, merge, save_state

log = logging.getLogger(__name__)

STALE_AFTER_FAILURES = 3


@dataclass
class VenueReport:
    venue_id: str
    name: str
    source: str
    status: str = "ok"  # ok | suspect | failed | skipped
    error: str | None = None
    events_read: int = 0
    added: int = 0
    updated: int = 0
    unchanged: int = 0
    unlisted: int = 0
    relisted: int = 0
    removed: int = 0
    filtered: int = 0
    stored: int = 0
    pages: int = 0
    llm_calls: int = 0
    cache_hits: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    seconds: float = 0.0
    consecutive_failures: int = 0
    last_success: str | None = None
    notes: list[str] = field(default_factory=list)


@dataclass
class RunReport:
    started: str
    finished: str = ""
    venues: list[VenueReport] = field(default_factory=list)
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    unpriced_llm_calls: int = 0
    llm_unavailable: str | None = None
    feeds: list[dict[str, Any]] = field(default_factory=list)
    files_changed: int = 0
    publish: dict[str, Any] | None = None

    @property
    def failed(self) -> list[VenueReport]:
        return [v for v in self.venues if v.status == "failed"]

    @property
    def attempted(self) -> list[VenueReport]:
        return [v for v in self.venues if v.status != "skipped"]

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=1) + "\n"


def make_fetcher(spec: Spec) -> Fetcher:
    defaults = spec.defaults
    return Fetcher(
        user_agent=defaults.user_agent,
        delay=defaults.request_delay_seconds,
        timeout=defaults.request_timeout_seconds,
        allow_private=defaults.allow_private_hosts,
        respect_robots=defaults.respect_robots,
        browser_timezone=defaults.timezone,
    )


def crawl_venue(venue: Venue, state: VenueState, ctx: RunContext) -> VenueReport:
    """Read one venue and fold the result into its state. Never raises."""
    report = VenueReport(venue_id=venue.id, name=venue.name, source=venue.source.type)
    started = time.monotonic()
    usage_before = ctx.extractor.usage.copy() if ctx.extractor else None
    state.last_attempt = ctx.now
    # A show that one read missed is only reported gone after a second read confirms it. For a
    # model-read venue that second read must be a real one, not the first answer replayed from
    # the cache because the page has not changed.
    # The forced reads are counted per set of doubtful shows, so one show that can never be
    # settled (it fell outside what the page covers) uses up its own allowance and no more,
    # and a newly missed show always gets its fresh read.
    doubtful = in_doubt(state, ctx.now, ctx.today(venue))
    if doubtful != state.in_doubt:
        state.in_doubt, state.forced_reads = doubtful, 0
    settle_doubt = bool(doubtful) and state.forced_reads < ctx.spec.defaults.missing_runs_before_unlisted
    # A listing set aside as probably broken is likewise read afresh until it is believed or
    # recovers, within an allowance of its own.
    recheck = (state.suspect_runs > 0 or state.replay_blocked) and state.suspect_reads < SUSPECT_FRESH_READS
    ctx.fresh_read = settle_doubt or recheck
    try:
        result = sources.collect(venue, ctx)
        if settle_doubt:
            state.forced_reads += 1
        if recheck:
            state.suspect_reads += 1
        if len(result.events) > MAX_LISTINGS:
            raise SourceError(f"the listing holds {len(result.events)} events, more than any venue's calendar ({MAX_LISTINGS}); not read")
        report.events_read = len(result.events)
        report.pages = result.pages
        report.llm_calls = result.llm_calls
        report.cache_hits = result.cache_hits
        report.notes.extend(result.notes)
        # An answer replayed from the cache is not a second opinion (see merge).
        replayed = result.llm_calls == 0 and result.cache_hits > 0
        days = [event.day for event in result.events]
        if result.cut_short and any(later < earlier for earlier, later in zip(days, days[1:])):
            # Pages beyond the limit were not read, and the ones that were are not in date order,
            # so a known show may simply sit on an unread page.
            result.partial = True
            report.notes.append("the pages that were read are not in date order; raise pagination.max_pages to read the whole listing")
        stats = merge(
            state,
            result.events,
            venue,
            ctx.spec,
            ctx.now,
            complete=not result.partial,
            covered_until=result.covered_until,
            listed_until=result.listed_until,
            fresh=not replayed,
            unread_ids=result.unread_ids,
        )
        report.added, report.updated, report.unchanged = stats.added, stats.updated, stats.unchanged
        report.unlisted, report.relisted, report.removed, report.filtered = stats.unlisted, stats.relisted, stats.removed, stats.filtered
        if result.partial:
            report.notes.append("part of the listing could not be read, so no show was counted as missing")
        if stats.note:
            report.notes.append(stats.note)
        if stats.refused:
            report.notes.append(f"{stats.refused} new listing(s) were not stored: the venue already has {MAX_STORED} events on file")
        if stats.suspicious:
            report.status = "suspect"
            report.notes.append(stats.suspicious)
        if stats.applied and state.suspect_runs == 0 and not state.replay_blocked and not in_doubt(state, ctx.now, ctx.today(venue)):
            state.suspect_reads = 0  # settled: the allowance is whole again for the next time
        if stats.applied:
            state.last_success = ctx.now
        state.last_error = None
        state.consecutive_failures = 0
    except (FetchError, SourceError, ExtractionError) as exc:
        report.status = "failed"
        report.error = str(exc)
    except Exception as exc:  # a bug in one source must not take the whole run down
        log.exception("unexpected error while reading %s", venue.id)
        report.status = "failed"
        report.error = f"unexpected {type(exc).__name__}: {exc}"
    if report.status == "failed":
        state.last_error = report.error
        state.consecutive_failures += 1
        if state.consecutive_failures >= STALE_AFTER_FAILURES:
            since = state.last_success.date().isoformat() if state.last_success else "never"
            report.notes.append(f"failed {state.consecutive_failures} runs in a row; last good read: {since}")
    if ctx.extractor and usage_before is not None:
        spent = ctx.extractor.usage.minus(usage_before)
        report.input_tokens, report.output_tokens, report.cost_usd = spent.input_tokens, spent.output_tokens, round(spent.cost_usd, 6)
    report.stored = len(state.events)
    report.consecutive_failures = state.consecutive_failures
    report.last_success = state.last_success.isoformat() if state.last_success else None
    report.seconds = round(time.monotonic() - started, 2)
    return report


def crawl(
    spec: Spec,
    state_dir: Path,
    now: datetime,
    *,
    only: set[str] | None = None,
    use_llm: bool = True,
    fetcher: Fetcher | None = None,
    extractor: Extractor | None = None,
    save: bool = True,
) -> tuple[dict[str, VenueState], RunReport]:
    """Crawl the selected venues. Returns every enabled venue's state and the report."""
    report = RunReport(started=now.isoformat())
    states: dict[str, VenueState] = {}
    own_fetcher = fetcher is None
    fetcher = fetcher or make_fetcher(spec)
    if extractor is None and use_llm:
        extractor = Extractor(spec.llm)
    if not use_llm:
        extractor = None
    ctx = RunContext(spec=spec, fetcher=fetcher, now=now, extractor=extractor, cache_dir=state_dir / "cache", save_cache=save)
    try:
        for venue in spec.venues:
            if not venue.enabled:
                continue
            state = load_state(state_dir, venue.id, quarantine=save)
            states[venue.id] = state
            needs_model_off = not use_llm and venue.source.needs_model
            if (only is not None and venue.id not in only) or needs_model_off:
                skipped = VenueReport(venue_id=venue.id, name=venue.name, source=venue.source.type, status="skipped", stored=len(state.events))
                if needs_model_off and (only is None or venue.id in only):
                    skipped.notes.append("needs a model, and model use is switched off for this run")
                report.venues.append(skipped)
                continue
            log.info("reading %s (%s)", venue.id, venue.source.type)
            venue_report = crawl_venue(venue, state, ctx)
            report.venues.append(venue_report)
            if save:
                save_state(state_dir, state)
            if venue_report.status == "failed":
                log.warning("%s failed: %s", venue.id, venue_report.error)
    finally:
        if own_fetcher:
            fetcher.close()
    if extractor is not None:
        report.llm_calls = extractor.usage.calls
        report.input_tokens = extractor.usage.input_tokens
        report.output_tokens = extractor.usage.output_tokens
        report.cost_usd = round(extractor.usage.cost_usd, 6)
        report.unpriced_llm_calls = extractor.usage.unpriced_calls
        report.llm_unavailable = extractor.unavailable
    return states, report


def load_states(spec: Spec, state_dir: Path) -> dict[str, VenueState]:
    return {venue.id: load_state(state_dir, venue.id) for venue in spec.venues if venue.enabled}


def format_summary(report: RunReport) -> str:
    """A plain-text table of the run for the console and cron mail."""
    rows = [("venue", "source", "status", "read", "new", "chg", "gone", "stored", "model", "note")]
    for v in report.venues:
        model = "-"
        if v.llm_calls or v.cache_hits:
            model = f"{v.llm_calls} call{'' if v.llm_calls == 1 else 's'}, {v.cache_hits} cached"
        note = "; ".join(part for part in (v.error, *v.notes) if part)
        if len(note) > 110:
            note = note[:107] + "..."
        rows.append((v.venue_id, v.source, v.status, str(v.events_read), str(v.added), str(v.updated), str(v.unlisted), str(v.stored), model, note))
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]) - 1)]
    lines = ["  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row[:-1])) + ("  " + row[-1] if row[-1] else "") for row in rows]
    attempted, failed = report.attempted, report.failed
    lines.append("")
    lines.append(f"{len(attempted) - len(failed)} of {len(attempted)} venues read successfully.")
    if report.llm_calls:
        cost = f"about ${report.cost_usd:.4f}"
        if report.unpriced_llm_calls:
            cost += f" ({report.unpriced_llm_calls} call(s) on models with no price on file, counted at a ceiling rate)"
        lines.append(f"Model use: {report.llm_calls} calls, {report.input_tokens} input and {report.output_tokens} output tokens, {cost}.")
    if report.llm_unavailable:
        lines.append(f"Model calls stopped early: {report.llm_unavailable}")
    if report.feeds:
        total = next((f["events"] for f in report.feeds if f["kind"] == "all"), 0)
        lines.append(f"Feeds: {len(report.feeds)} calendars, {total} events in all.ics, {report.files_changed} file(s) changed.")
    if report.publish:
        lines.append(f"Publish: {report.publish.get('message', '')}")
    return "\n".join(lines)


__all__ = [
    "ExtractionUnavailable",
    "RunReport",
    "VenueReport",
    "crawl",
    "crawl_venue",
    "format_summary",
    "load_states",
    "make_fetcher",
]
