"""Command-line entry point: ``shows run | render | publish | validate | probe | preview | check-model``."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime
from pathlib import Path

from . import __version__
from .pipeline import RunReport, crawl, format_summary, load_states
from .publish import PublishError, describe, publish
from .render import write_feeds
from .spec import Spec, SpecError, load_spec
from .timeutil import UTC

log = logging.getLogger("show_aggregator")

EXIT_OK = 0
EXIT_PARTIAL = 1
EXIT_FAILED = 2
EXIT_USAGE = 64


def _paths(parser: argparse.ArgumentParser, *, state: bool = True, out: bool = True) -> None:
    parser.add_argument("--spec", default=os.environ.get("SHOWS_SPEC", "venues.yaml"), help="venue spec file (env SHOWS_SPEC, default venues.yaml)")
    if state:
        parser.add_argument("--state", default=os.environ.get("SHOWS_STATE", "state"), help="state folder (env SHOWS_STATE, default ./state)")
    if out:
        parser.add_argument("--out", default=os.environ.get("SHOWS_OUT", "out"), help="output folder for feeds (env SHOWS_OUT, default ./out)")


def _user_agent(value: str) -> str:
    from .spec import check_user_agent

    try:
        return check_user_agent(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="shows", description="Turn venue listings into subscribable calendar feeds.")
    parser.add_argument("--version", action="version", version=f"shows {__version__}")
    parser.add_argument("-v", "--verbose", action="count", default=0, help="more logging (-vv for debug)")
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="crawl venues, update the store, render feeds, optionally publish")
    _paths(run)
    run.add_argument("--venue", action="append", metavar="ID", help="only crawl this venue (repeatable); feeds still include every venue")
    run.add_argument("--no-llm", action="store_true", help="skip venues that need a model")
    run.add_argument("--publish", action="store_true", help="push the feeds to the Pages repository in the spec")
    run.add_argument("--dry-run", action="store_true", help="crawl and report, but write nothing")
    run.add_argument("--strict", action="store_true", help="exit 1 if any venue failed (default: only if all did)")

    render = commands.add_parser("render", help="re-render feeds from the store without crawling")
    _paths(render)

    pub = commands.add_parser("publish", help="push the already rendered feeds to the Pages repository")
    _paths(pub)

    validate = commands.add_parser("validate", help="check the spec file")
    _paths(validate, state=False, out=False)

    probe = commands.add_parser("probe", help="inspect a venue URL and draft its spec entry")
    probe.add_argument("url", help="the venue's events page")
    probe.add_argument("--name", help="venue name for the drafted entry")
    probe.add_argument("--city", default="CITY", help="city id for the drafted entry")
    probe.add_argument("--browser", action="store_true", help="also render the page in headless Chromium and compare")
    probe.add_argument("--json", action="store_true", help="print findings as JSON instead of text")
    probe.add_argument("--user-agent", type=_user_agent, help="override the User-Agent header")

    preview = commands.add_parser("preview", help="show what would be read for one venue, without calling a model")
    _paths(preview, state=False, out=False)
    preview.add_argument("--venue", required=True, metavar="ID")
    preview.add_argument("--chars", type=int, default=3000, help="how much of each page's text to print (default 3000; 0 for all)")

    check = commands.add_parser("check-model", help="score model tiers on a venue page against that venue's structured feed")
    _paths(check, out=False)
    check.add_argument("--venue", required=True, metavar="ID", help="a venue with a structured source (ical, tribe, squarespace or jsonld)")
    check.add_argument("--page", required=True, metavar="URL", help="the human-facing listing page for the same venue")
    check.add_argument("--tiers", default="haiku", help="comma-separated tiers to compare (default haiku)")
    check.add_argument("--browser", action="store_true", help="render the page in headless Chromium first")
    return parser


def _load(args: argparse.Namespace) -> Spec:
    return load_spec(args.spec)


def _render(spec: Spec, states, out_dir: Path, now: datetime, report: RunReport | None = None):
    feeds, changed = write_feeds(spec, states, out_dir, now)
    if report is not None:
        report.feeds = [feed.__dict__ for feed in feeds]
        report.files_changed = changed
    return feeds, changed


def _publish(spec: Spec, out_dir: Path, state_dir: Path, now: datetime) -> dict:
    if spec.publish is None:
        raise PublishError("the spec has no publish section")
    return describe(publish(spec.publish, out_dir, state_dir / "publish", now))


def cmd_run(args: argparse.Namespace) -> int:
    spec = _load(args)
    state_dir, out_dir = Path(args.state), Path(args.out)
    now = datetime.now(UTC).replace(microsecond=0)
    only = set(args.venue) if args.venue else None
    if only:
        unknown = only - {v.id for v in spec.venues}
        if unknown:
            print(f"unknown venue id(s): {', '.join(sorted(unknown))}", file=sys.stderr)
            return EXIT_USAGE
    states, report = crawl(spec, state_dir, now, only=only, use_llm=not args.no_llm, save=not args.dry_run)
    code = EXIT_OK
    if not args.dry_run:
        try:
            _render(spec, states, out_dir, now, report)
        except (ValueError, OverflowError) as exc:
            # Never publish after a failed render: the output directory still holds the last good feeds.
            print(f"feeds were not written: {exc}", file=sys.stderr)
            args.publish = False
            code = EXIT_FAILED
        if args.publish:
            try:
                report.publish = _publish(spec, out_dir, state_dir, now)
            except PublishError as exc:
                report.publish = {"pushed": False, "commit": None, "message": f"FAILED: {exc}"}
                code = EXIT_FAILED
    report.finished = datetime.now(UTC).replace(microsecond=0).isoformat()
    if not args.dry_run:
        state_dir.mkdir(parents=True, exist_ok=True)
        (state_dir / "report.json").write_text(report.to_json(), encoding="utf-8")
    print(format_summary(report))
    attempted, failed = report.attempted, report.failed
    if attempted and len(failed) == len(attempted):
        return EXIT_FAILED
    if code == EXIT_OK and failed and args.strict:
        return EXIT_PARTIAL
    return code


def cmd_render(args: argparse.Namespace) -> int:
    spec = _load(args)
    now = datetime.now(UTC).replace(microsecond=0)
    feeds, changed = _render(spec, load_states(spec, Path(args.state)), Path(args.out), now)
    total = next((f.events for f in feeds if f.kind == "all"), 0)
    print(f"Rendered {len(feeds)} calendars ({total} events in all.ics) into {args.out}; {changed} file(s) changed.")
    return EXIT_OK


def cmd_publish(args: argparse.Namespace) -> int:
    spec = _load(args)
    now = datetime.now(UTC).replace(microsecond=0)
    try:
        result = _publish(spec, Path(args.out), Path(args.state), now)
    except PublishError as exc:
        print(f"publish failed: {exc}", file=sys.stderr)
        return EXIT_FAILED
    print(result["message"])
    return EXIT_OK


def cmd_validate(args: argparse.Namespace) -> int:
    spec = _load(args)
    venues = [v for v in spec.venues if v.enabled]
    by_type: dict[str, int] = {}
    for venue in venues:
        by_type[venue.source.type] = by_type.get(venue.source.type, 0) + 1
    kinds = ", ".join(f"{count} {kind}" for kind, count in sorted(by_type.items()))
    cities = {v.city for v in venues}
    print(f"{args.spec} is valid: {len(venues)} enabled venue(s) ({kinds}) in {len(cities)} cities, {len(spec.regions)} region(s).")
    needs_model = [v.id for v in venues if v.source.needs_model]
    if needs_model:
        print(f"Venues read with a model: {', '.join(needs_model)}")
    return EXIT_OK


def cmd_probe(args: argparse.Namespace) -> int:
    from .probe import format_report, probe

    findings = probe(args.url, name=args.name, city=args.city, use_browser=args.browser, user_agent=args.user_agent)
    if args.json:
        import json

        print(json.dumps(findings.to_dict(), indent=1))
    else:
        print(format_report(findings))
    return EXIT_OK if findings.recommended else EXIT_PARTIAL


def cmd_preview(args: argparse.Namespace) -> int:
    from . import sources
    from .fetch import FetchError
    from .pipeline import make_fetcher
    from .sources import RunContext, SourceError
    from .sources.base import fetch_listing_pages
    from .sources.html import MIN_TEXT, page_text
    from .sources.images import find_images

    spec = _load(args)
    try:
        venue = spec.venue(args.venue)
    except KeyError:
        print(f"unknown venue id: {args.venue}", file=sys.stderr)
        return EXIT_USAGE
    now = datetime.now(UTC).replace(microsecond=0)
    with make_fetcher(spec) as fetcher:
        ctx = RunContext(spec=spec, fetcher=fetcher, now=now)
        try:
            if venue.source.type == "html":
                # The same test a run applies: a numbered listing ends at its first page without text.
                zone = spec.timezone_of(venue)
                for page in fetch_listing_pages(venue, ctx, lambda page: len(page_text(page, venue.source, zone)) >= MIN_TEXT):
                    text = page_text(page, venue.source, zone)
                    print(f"=== {page.url}: {len(text):,} characters, roughly {len(text) // 4:,} tokens for the model ===")
                    print(text if args.chars <= 0 else text[: args.chars])
                    if 0 < args.chars < len(text):
                        print(f"... ({len(text) - args.chars:,} more characters; --chars 0 prints everything)")
            elif venue.source.type == "images":
                for page in fetch_listing_pages(venue, ctx):
                    refs = find_images(page, venue)
                    print(f"=== {page.url}: {len(refs)} candidate image(s); the first {venue.source.max_images} large enough are read ===")
                    shown = venue.source.max_images * 3  # as many as a run would look at
                    for ref in refs[:shown]:
                        print(f"- {ref.url}")
                        if ref.context:
                            print("    " + ref.context.replace("\n", "\n    ")[:300])
                    if len(refs) > shown:
                        print(f"... and {len(refs) - shown} more")
            else:
                result = sources.collect(venue, ctx)
                tz = spec.timezone_of(venue)
                print(f"=== {venue.name}: {len(result.events)} event(s) from the {venue.source.type} source, before filters ===")
                for event in sorted(result.events, key=lambda e: (e.day, e.start.isoformat() if e.start else "")):
                    when = event.start.astimezone(tz).strftime("%a %Y-%m-%d %H:%M") if event.start else f"{event.day} (all day)"
                    print(f"{when}  {event.title}" + (f"  [{event.price}]" if event.price else ""))
                for note in result.notes:
                    print(f"note: {note}")
        except (FetchError, SourceError) as exc:
            print(f"could not read {venue.id}: {exc}", file=sys.stderr)
            return EXIT_FAILED
    return EXIT_OK


def cmd_check_model(args: argparse.Namespace) -> int:
    from .extract import ExtractionError
    from .fetch import FetchError
    from .modelcheck import check_model, format_scores
    from .sources import SourceError

    spec = _load(args)
    try:
        venue = spec.venue(args.venue)
    except KeyError:
        print(f"unknown venue id: {args.venue}", file=sys.stderr)
        return EXIT_USAGE
    tiers = [t.strip() for t in args.tiers.split(",") if t.strip()]
    bad = [t for t in tiers if t not in ("haiku", "sonnet", "opus")]
    if bad or not tiers:
        print(f"--tiers takes haiku, sonnet and/or opus (got {args.tiers!r})", file=sys.stderr)
        return EXIT_USAGE
    try:
        scores = check_model(spec, venue, args.page, tiers, use_browser=args.browser)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_USAGE
    except (FetchError, SourceError, ExtractionError) as exc:
        print(f"check-model could not run: {exc}", file=sys.stderr)
        return EXIT_FAILED
    print(format_scores(scores))
    return EXIT_OK


COMMANDS = {
    "run": cmd_run,
    "render": cmd_render,
    "publish": cmd_publish,
    "validate": cmd_validate,
    "probe": cmd_probe,
    "preview": cmd_preview,
    "check-model": cmd_check_model,
}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    level = logging.WARNING if args.verbose == 0 else logging.INFO if args.verbose == 1 else logging.DEBUG
    logging.basicConfig(level=level, format="%(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    try:
        return COMMANDS[args.command](args)
    except SpecError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_USAGE
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
