"""The event store: one JSON file per venue, plus the merge that keeps identities stable.

Merging a fresh crawl into the store is where an event keeps its UID across
runs, where edits bump its sequence number, and where a show that vanished
from the venue's listing is flagged instead of silently disappearing.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, ValidationError

from .models import Event, RawEvent, clean_text, event_key, normalize_title
from .spec import Filters, Spec, Venue
from .timeutil import UTC, end_after, to_utc

log = logging.getLogger(__name__)

PRUNE_AFTER_DAYS = 45
FUZZY_THRESHOLD = 0.86
SUSPICIOUS_MIN_KNOWN = 6
SUSPICIOUS_RATIO = 0.5
SUSPECT_RUNS_BEFORE_ACCEPT = 3
"""A read that looks broken is set aside; the same picture this many runs in a row is taken as real."""
SUSPECT_FRESH_READS = SUSPECT_RUNS_BEFORE_ACCEPT + 2
"""How many runs in a row may pay for a fresh model read on that account, so that a listing which
stays doubtful without ever being accepted (its reads are also incomplete) does not cost a call
every run for good."""
MAX_LISTINGS = 5000
"""More listings than this from one venue in one read is a broken or hostile page, not a calendar."""
MAX_STORED = 2 * MAX_LISTINGS
"""Events one venue may have on file. A page that prints new names on every request would
otherwise grow the store and the feed without end."""
FUZZY_DAY_LIMIT = 200
"""Stored events on one day beyond which titles are no longer compared for likeness: no venue
has that many shows in a day, and the comparison is made pair by pair."""
FEATURED_MAX = 3
"""How many shows printed above the earliest one may be a "featured" strip (see ``_listing_edge``)."""
MAX_ALL_DAY_SPAN = timedelta(days=366)
"""A multi-day entry longer than this is a placeholder end date (9999-12-31 and the like), not a real run."""



def believable_end(day: date, end_day: date | None) -> date | None:
    """The last day of a multi-day entry, or None if there is none or it is a placeholder."""
    return end_day if end_day is not None and day < end_day <= day + MAX_ALL_DAY_SPAN else None


_STATUS_WORDS = {
    "cancelled": re.compile(r"\bcancell?ed\b", re.IGNORECASE),
    "postponed": re.compile(r"\bpostponed\b", re.IGNORECASE),
    "sold_out": re.compile(r"\bsold[ -]?out\b", re.IGNORECASE),
}
_OPENERS = ":-–—|*([!"
_CLOSERS = ":-–—|*)]!"
_HEDGES = {"NOT", "NEVER", "ALMOST", "NEARLY", "NEAR", "THE", "A", "AN", "NO"}


def _is_banner(title: str, word: re.Pattern[str]) -> bool:
    """Whether a status word is used as a banner on a title, rather than being part of its name.

    "CANCELLED: The Band", "The Band (sold out)", "[POSTPONED] Gala" and
    "The Band SOLD OUT" count. A band called The Postponed, a show named
    "Sold Out Crowd", "ALMOST SOLD OUT" and a title printed wholly in
    capitals that merely ends in such a word do not.
    """
    text = title.strip()
    for match in word.finditer(text):
        before, after = text[: match.start()].rstrip(), text[match.end() :].lstrip()
        at_start = not before.strip("*[(")
        at_end = not after.strip("*])!.")
        if at_start and at_end:
            return True
        if at_start and after[:1] and after[0] in _CLOSERS:
            return True
        if at_end and before[-1:] and before[-1] in _OPENERS:
            return True
        if (at_start or at_end) and match.group(0).isupper():
            # A bare word in capitals at either end, on a title that is not itself in capitals.
            letters = [ch for ch in before + after if ch.isalpha()]
            shouting = bool(letters) and sum(ch.isupper() for ch in letters) > 0.7 * len(letters)
            previous = before.split()[-1].strip(",;").upper() if before.split() else ""
            if not shouting and previous not in _HEDGES:
                return True
    return False


_UID_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


class VenueState(BaseModel):
    venue_id: str
    last_attempt: datetime | None = None
    last_success: datetime | None = None
    last_error: str | None = None
    consecutive_failures: int = 0
    suspect_runs: int = 0
    """Consecutive reads set aside as probably broken."""
    suspect_reads: int = 0
    """Runs that re-read an unchanged page with the model because the last read was set aside."""
    replay_blocked: bool = False
    """The last read replayed cached model answers and so could not settle something it found:
    a listing that looked broken, or a show due to be confirmed gone. The next read is a fresh one."""
    forced_reads: int = 0
    """Runs that re-read the page with the model although it had not changed, for the shows in ``in_doubt``."""
    in_doubt: list[str] = Field(default_factory=list)
    """UIDs of the shows the forced reads were for; a different set starts the count again."""
    shared_ids: list[str] = Field(default_factory=list)
    """Source ids seen on more than one listing at once. They are extended with each listing's date
    and time from then on, including when only one listing carries the id."""
    events: dict[str, Event] = Field(default_factory=dict)


@dataclass
class MergeStats:
    seen: int = 0
    added: int = 0
    updated: int = 0
    unchanged: int = 0
    unlisted: int = 0
    relisted: int = 0
    removed: int = 0
    filtered: int = 0
    refused: int = 0
    """New listings not stored because the venue already holds ``MAX_STORED`` events."""
    suspicious: str | None = None
    applied: bool = True
    """False when the read was set aside and the stored events left as they were."""
    note: str | None = None


# -- persistence ----------------------------------------------------------


def state_path(state_dir: Path, venue_id: str) -> Path:
    return state_dir / "venues" / f"{venue_id}.json"


def load_state(state_dir: Path, venue_id: str, *, quarantine: bool = True) -> VenueState:
    """Read a venue's state. ``quarantine=False`` (dry runs) never touches the file, readable or not."""
    path = state_path(state_dir, venue_id)
    if not path.exists():
        return VenueState(venue_id=venue_id)
    try:
        state = VenueState.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValidationError, ValueError) as exc:
        if not quarantine:
            log.error("state for %s is unreadable (%s); left as it is, continuing as if empty", venue_id, type(exc).__name__)
            return VenueState(venue_id=venue_id)
        # Never overwrite a state file we could not read: keep it for inspection.
        backup = path.with_suffix(".corrupt.json")
        try:
            path.replace(backup)
        except OSError:
            log.error("state for %s is unreadable (%s) and could not be moved aside; continuing as if empty", venue_id, type(exc).__name__)
        else:
            log.error("state for %s was unreadable (%s); moved to %s and starting empty", venue_id, type(exc).__name__, backup)
        return VenueState(venue_id=venue_id)
    for event in state.events.values():
        # Files written by older versions may hold a placeholder end date.
        event.end_day = believable_end(event.day, event.end_day)
    return state


def save_state(state_dir: Path, state: VenueState) -> None:
    path = state_path(state_dir, state.venue_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = state.model_dump(mode="json")
    data["events"] = dict(sorted(data["events"].items(), key=lambda kv: (kv[1]["day"], kv[1]["start"] or "", kv[0])))
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


# -- filters --------------------------------------------------------------


def _matches(patterns: list[str], values: list[str]) -> bool:
    return any(re.search(pattern, value, re.IGNORECASE) for pattern in patterns for value in values)


def passes_filters(title: str, categories: list[str], filters: Filters) -> bool:
    if _matches(filters.exclude_title, [title]) or _matches(filters.exclude_category, categories):
        return False
    if filters.include_title or filters.include_category:
        return _matches(filters.include_title, [title]) or _matches(filters.include_category, categories)
    return True


# -- normalization --------------------------------------------------------


def _status(raw: RawEvent) -> str:
    if raw.status is not None:
        return raw.status  # the source said so itself; do not second-guess it from the title
    for status, word in _STATUS_WORDS.items():
        if _is_banner(raw.title, word):
            return status
    return "scheduled"


def web_link(value: str | None) -> str | None:
    """A link fit to publish: an absolute http(s) URL with a host and no spaces, or None.

    Whatever a source hands over goes through here, so that no feed carries a
    ``javascript:`` or ``file:`` link, or text that is not a link at all.
    """
    value = clean_text(value)
    if not value or len(value) > 2000 or any(ch.isspace() for ch in value):
        return None
    try:
        parts = urlsplit(value)
        host = parts.hostname
    except ValueError:
        return None
    return value if parts.scheme in ("http", "https") and host else None


def _fields(raw: RawEvent, venue: Venue, spec: Spec) -> dict:
    """Canonical content fields of an event, with times in UTC."""
    title = clean_text(raw.title) or "Untitled"
    all_day = raw.all_day or raw.start is None
    start = None if all_day else to_utc(raw.start)
    end = None
    doors = None
    if start is not None:
        end = to_utc(end_after(raw.start, raw.end, spec.duration_of(venue)))  # type: ignore[arg-type]
        if raw.doors is not None and raw.doors <= raw.start:  # type: ignore[operator]
            doors = to_utc(raw.doors)
            if doors == start:
                doors = None
    return dict(
        title=title,
        day=raw.day,
        start=start,
        end=end,
        end_day=believable_end(raw.day, raw.end_day) if all_day else None,
        doors=doors,
        all_day=all_day,
        price=clean_text(raw.price),
        url=web_link(raw.url),
        ticket_url=web_link(raw.ticket_url) if web_link(raw.ticket_url) != web_link(raw.url) else None,
        description=clean_text(raw.description),
        categories=sorted({c for cat in raw.categories if (c := clean_text(cat))}),
        age=clean_text(raw.age),
        room=clean_text(raw.room),
        image_url=web_link(raw.image_url),
        status=_status(raw),
    )


HASHED = ("title", "day", "start", "end", "end_day", "doors", "all_day", "price", "url", "ticket_url", "description", "categories", "age", "room", "status")


def content_hash(event: Event) -> str:
    payload = {name: getattr(event, name) for name in HASHED}
    payload["listed"] = event.listed
    blob = json.dumps(payload, sort_keys=True, default=str)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:16]


# -- identity -------------------------------------------------------------


def similarity(a: str, b: str) -> float:
    """Likeness of two titles in [0, 1], forgiving added supporting acts."""
    a, b = normalize_title(a), normalize_title(b)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    shorter, longer = sorted((a, b), key=len)
    if len(shorter) >= 8 and _contains_words(longer, shorter):
        return 0.9
    return SequenceMatcher(None, a, b).ratio()


def _contains_words(longer: str, shorter: str) -> bool:
    """Whether ``shorter`` appears in ``longer`` as whole words (both already normalized)."""
    return bool(shorter) and f" {shorter} " in f" {longer} "


def _same_show_retitled(event: Event, fields: dict) -> bool:
    """Same day and start, and one title holds the other: "Wilco" becoming "Wilco with Special Guests"."""
    if event.day != fields["day"] or event.start != fields["start"]:
        return False
    a, b = normalize_title(event.title), normalize_title(fields["title"])
    shorter, longer = sorted((a, b), key=len)
    return _contains_words(longer, shorter)


def _source_uid(venue_id: str, source_id: str) -> str:
    safe = _UID_SAFE.sub("-", source_id).strip("-")
    if not safe or len(safe) > 80 or safe != source_id:
        safe = (safe[:40] + "-" if safe else "") + hashlib.sha1(source_id.encode("utf-8")).hexdigest()[:12]
    return f"{venue_id}-s-{safe}@show-aggregator"


def _hash_uid(venue_id: str, fields: dict) -> str:
    stamp = fields["start"].strftime("%H%M") if fields["start"] else "allday"
    raw = f"{venue_id}|{fields['day'].isoformat()}|{normalize_title(fields['title'])}|{stamp}"
    return f"{venue_id}-h-{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:16]}@show-aggregator"


def _unique_urls(items: list[dict]) -> set[str]:
    counts: dict[str, int] = {}
    for item in items:
        for url in {item.get("url"), item.get("ticket_url")} - {None}:
            counts[url] = counts.get(url, 0) + 1
    return {url for url, count in counts.items() if count == 1}


def _same_listing(event: Event, fields: dict) -> bool:
    return event.day == fields["day"] and event.start == fields["start"] and normalize_title(event.title) == normalize_title(fields["title"])


def _match_all(
    incoming: list[tuple[dict, str | None]], stored: dict[str, Event], movable: Callable[[Event], bool] = lambda event: True
) -> list[Event | None]:
    """Pair each incoming listing with the stored event it continues, strongest evidence first.

    Each rule runs over every still-unmatched listing before the next rule is
    tried, so a weak match can never take a stored event that another listing
    matches better. ``movable`` says whether a stored event may be matched to
    a listing on another day: a show that has already taken place cannot have
    been rescheduled, so its record is never moved to a new date.
    """
    pool = dict(stored)
    result: list[Event | None] = [None] * len(incoming)

    def take(index: int, event: Event) -> None:
        result[index] = event
        del pool[event.uid]

    def by_source_id(same_day_only: bool) -> None:
        by_id = {event.source_id: event for event in pool.values() if event.source_id}
        for index, (fields, source_id) in enumerate(incoming):
            found = by_id.get(source_id) if source_id and result[index] is None else None
            if found is None or found.uid not in pool:
                continue
            if found.day == fields["day"] or (not same_day_only and movable(found)):
                take(index, found)

    # 1. The source's own id, on the same day.
    by_source_id(same_day_only=True)
    # 2. Same day, same title, same start. This comes before an id match on another day, so that
    # a record still holding an id the source has since reused cannot take a listing from the
    # record that is plainly the same show.
    exact: dict[tuple, list[Event]] = {}
    for event in pool.values():
        exact.setdefault((event.day, event.start, normalize_title(event.title)), []).append(event)
    for index, (fields, _) in enumerate(incoming):
        if result[index] is None:
            same = exact.get((fields["day"], fields["start"], normalize_title(fields["title"])), [])
            found = next((event for event in same if event.uid in pool), None)
            if found is not None:
                take(index, found)
    # 3. The source's own id on another day: a rescheduled show.
    by_source_id(same_day_only=False)
    # Whatever is left in the pool has no id, or an id this crawl no longer carries (the site
    # was rebuilt, the source type changed), so the remaining rules may use it.
    # 4. Same event-specific link (survives renames and reschedules).
    incoming_urls = _unique_urls([fields for fields, _ in incoming])
    stored_urls = _unique_urls([{"url": e.url, "ticket_url": e.ticket_url} for e in stored.values()])
    for index, (fields, _) in enumerate(incoming):
        if result[index] is not None:
            continue
        for url in (fields.get("url"), fields.get("ticket_url")):
            if url and url in incoming_urls and url in stored_urls:
                found = next((event for event in pool.values() if url in (event.url, event.ticket_url)), None)
                if found is not None and (found.day == fields["day"] or movable(found)):
                    take(index, found)
                    break
    # 5. Same day and a similar title. If several qualify, the start time must agree.
    by_day: dict[date, list[Event]] = {}
    for event in pool.values():
        by_day.setdefault(event.day, []).append(event)
    for index, (fields, _) in enumerate(incoming):
        if result[index] is not None or len(by_day.get(fields["day"], [])) > FUZZY_DAY_LIMIT:
            continue
        same_day = [
            e
            for e in by_day.get(fields["day"], [])
            if e.uid in pool and (similarity(e.title, fields["title"]) >= FUZZY_THRESHOLD or _same_show_retitled(e, fields))
        ]
        if len(same_day) == 1:
            take(index, same_day[0])
        else:
            found = next((event for event in same_day if event.start == fields["start"]), None)
            if found is not None:
                take(index, found)
    return result


# -- merge ----------------------------------------------------------------


def _is_upcoming(event: Event, now: datetime, today: date) -> bool:
    if event.start is not None:
        return event.start > now
    return event.day > today


def _listing_edge(days: list[date]) -> date | None:
    """The last day a listing reaches, going by the order it is printed in.

    Venues often print a few "featured" shows above their date-ordered list.
    One of those, months ahead, must not make the list look as if it reached
    that far, so a handful of shows printed before the earliest one do not count.
    """
    if not days:
        return None
    first = days.index(min(days))
    body = days[first:] if first <= FEATURED_MAX and first * 2 < len(days) else days
    return max(body)


def in_doubt(state: VenueState, now: datetime, today: date) -> list[str]:
    """UIDs of listed, upcoming shows that one read has missed and no read has yet confirmed gone."""
    return sorted(e.uid for e in state.events.values() if e.listed and e.missing_count > 0 and _is_upcoming(e, now, today))


def _incoming(raws: list[RawEvent], venue: Venue, spec: Spec, today: date, stats: MergeStats, shared_ids: set[str]) -> list[tuple[dict, str | None]]:
    """Normalize, filter and de-duplicate a crawl's listings. ``shared_ids`` is updated in place."""
    filters = spec.filters_of(venue)
    latest = today + timedelta(days=spec.defaults.horizon_days)
    kept: list[tuple[dict, str | None]] = []
    seen_keys: set[tuple] = set()
    for raw in raws:
        if raw.day > latest:
            continue  # beyond the look-ahead: usually a placeholder or a mistyped year
        try:
            fields = _fields(raw, venue, spec)
        except (OverflowError, ValueError):
            continue  # a date at the very edge of the calendar is a placeholder, not a show
        if not passes_filters(fields["title"], fields["categories"], filters):
            stats.filtered += 1
            continue
        key = (fields["day"], fields["start"], normalize_title(fields["title"]))
        if key in seen_keys:
            continue
        seen_keys.add(key)
        kept.append((fields, clean_text(raw.source_id)))
    # A source that reuses one id for several listings cannot identify them by it alone. Such
    # an id is extended from each listing's own date, time and title, never from its position
    # on the page, and stays extended once it has been seen shared.
    counts: dict[str, int] = {}
    for _, source_id in kept:
        if source_id:
            counts[source_id] = counts.get(source_id, 0) + 1
    shared_ids.update(source_id for source_id, count in counts.items() if count > 1)

    def extended(fields: dict, source_id: str) -> str:
        # Date and time alone would name a slot, not a show: a record left holding a slot's id
        # would then capture whichever show is next alone in that slot.
        stamp = fields["start"].strftime("%H%M") if fields["start"] else "allday"
        digest = hashlib.sha1(normalize_title(fields["title"]).encode("utf-8")).hexdigest()[:8]
        return f"{source_id}#{fields['day'].isoformat()}#{stamp}#{digest}"

    result: list[tuple[dict, str | None]] = []
    used: set[str] = set()
    for fields, original in kept:
        source_id = extended(fields, original) if original and original in shared_ids else original
        if source_id:
            base, n = source_id, 2
            while source_id in used:  # last resort; the title hash above already tells listings apart
                source_id = f"{base}#{n}"
                n += 1
            used.add(source_id)
        result.append((fields, source_id))
    return result


def merge(
    state: VenueState,
    raws: list[RawEvent],
    venue: Venue,
    spec: Spec,
    now: datetime,
    *,
    complete: bool = True,
    covered_until: date | None = None,
    listed_until: date | None = None,
    fresh: bool = True,
    unread_ids: Iterable[str] = (),
) -> MergeStats:
    """Fold a successful crawl into the venue's stored events.

    ``complete`` is False when the source could not read part of the listing
    (a skipped page or flyer): what it did read is stored, but nothing is
    counted as missing. ``covered_until`` is the last day the source is known
    to have covered. Without it the listing vouches only for the days before
    the last one it reaches: a page that shows "the next N shows" may be cut
    off in the middle of that last day. ``listed_until`` is that last day when
    the source knows it better than the events show (the nights of a repeating
    calendar entry run to the end of the window whatever the feed lists).
    ``fresh`` is False when the result is a replay of an earlier model answer
    for an unchanged page: a replay may note that a show is missing, but it is
    not a second opinion, so it can neither confirm the show gone nor get a
    doubtful listing accepted. ``unread_ids`` are source ids of entries that
    are in the listing but could not be read; their shows are left as they are.
    """
    stats = MergeStats()
    filters = spec.filters_of(venue)
    today = now.astimezone(spec.timezone_of(venue)).date()
    threshold = spec.defaults.missing_runs_before_unlisted
    state.replay_blocked = False

    # Stored events the current filters would drop go away at once.
    for uid in [uid for uid, e in state.events.items() if not passes_filters(e.title, e.categories, filters)]:
        del state.events[uid]
        stats.removed += 1
    # A show that has taken place can no longer be confirmed either way.
    for event in state.events.values():
        if event.listed and event.missing_count and not _is_upcoming(event, now, today):
            event.missing_count = 0

    shared_ids = set(state.shared_ids)
    incoming = _incoming(raws, venue, spec, today, stats, shared_ids)
    stats.seen = len(incoming)
    upcoming_listed = [e for e in state.events.values() if e.listed and _is_upcoming(e, now, today)]
    # A read that looks broken is set aside untouched. If the listing looks the same for
    # several runs in a row it is taken as real, so a venue that truly clears its calendar
    # is still reported, only later.
    accept = complete and fresh and state.suspect_runs + 1 >= SUSPECT_RUNS_BEFORE_ACCEPT

    def set_aside(reason: str) -> MergeStats:
        if complete and fresh:
            state.suspect_runs += 1
            reason += f" (run {state.suspect_runs} of {SUSPECT_RUNS_BEFORE_ACCEPT} before this is accepted as real)"
        elif not fresh:
            state.replay_blocked = True  # a replay cannot be counted; the next read is a real one
        stats.suspicious = reason + "; kept the stored data"
        stats.applied = False
        return stats

    # Only shows not already counted missing by an accepted read can make a read suspect.
    empty_suspect = not incoming and any(e.missing_count == 0 for e in upcoming_listed)
    if empty_suspect and not accept:
        return set_aside(f"the crawl returned no events while {len(upcoming_listed)} upcoming ones are on file")
    if not incoming:
        covered_until = date.max  # an empty listing that is believed covers everything

    # A show that has taken place cannot have been rescheduled. One with a date but no time
    # counts as still ahead through its own day.
    plan = _match_all(incoming, state.events, lambda event: _is_upcoming(event, now, today) or (event.start is None and event.day >= today))
    matched = {event.uid for event in plan if event is not None}
    days = [fields["day"] for fields, _ in incoming]
    if covered_until is not None:
        covered = max(days + [covered_until])
        in_window = [e for e in upcoming_listed if e.day <= covered]
    else:
        edge = _listing_edge(days) or today
        if listed_until is not None:
            edge = min(edge, listed_until)
        in_window = [e for e in upcoming_listed if e.day < edge]
    unread = tuple(unread_ids)

    def is_unread(event: Event) -> bool:
        return bool(event.source_id) and any(event.source_id == uid or event.source_id.startswith(uid + "#") for uid in unread)

    in_window = [e for e in in_window if not is_unread(e)]
    absent = [e for e in in_window if e.uid not in matched]
    missing = absent if complete else []
    newly_missing = [e for e in missing if e.missing_count == 0]
    allowed = len(in_window) * (1 - SUSPICIOUS_RATIO)
    lost_most = bool(incoming) and len(in_window) >= SUSPICIOUS_MIN_KNOWN and len(newly_missing) > allowed
    if lost_most and not accept:
        return set_aside(f"{len(newly_missing)} of {len(in_window)} known upcoming shows are absent from this crawl")
    if complete and fresh and (empty_suspect or lost_most):
        stats.note = f"accepted a listing that had looked broken for {state.suspect_runs + 1} runs in a row"
    # "In a row" ends with any read that brings the known shows back, also one that is
    # incomplete or replayed: otherwise a venue whose reads are always incomplete would keep
    # the count from an outage long past, and its next outage would be believed at once.
    healthy = bool(incoming) and sum(1 for e in absent if e.missing_count == 0) <= allowed
    if (complete and fresh) or healthy:
        state.suspect_runs = 0
    state.shared_ids = sorted(shared_ids)

    for (fields, source_id), event in zip(incoming, plan):
        if event is None:
            if len(state.events) >= MAX_STORED:
                stats.refused += 1
                continue
            uid = _source_uid(venue.id, source_id) if source_id else _hash_uid(venue.id, fields)
            base, n = uid, 2
            while uid in state.events:
                name, _, domain = base.partition("@")
                uid = f"{name}-{n}@{domain}"
                n += 1
            event = Event(
                uid=uid,
                venue_id=venue.id,
                source_id=source_id,
                key=event_key(venue.id, fields["day"], fields["title"]),
                first_seen=now,
                last_seen=now,
                last_modified=now,
                **fields,
            )
            event.content_hash = content_hash(event)
            state.events[uid] = event
            stats.added += 1
            continue
        was_listed = event.listed
        if not complete and event.start is not None and fields["start"] is None and event.day == fields["day"]:
            # An incomplete read (the show's own page failed) gives the date alone: that does not
            # take a known time away.
            fields = {**fields, "start": event.start, "end": event.end, "doors": event.doors, "all_day": event.all_day, "end_day": event.end_day}
        for name, value in fields.items():
            setattr(event, name, value)
        event.key = event_key(venue.id, fields["day"], fields["title"])
        if source_id:
            event.source_id = source_id  # the UID stays; only the lookup key follows the source
        event.listed = True
        event.missing_count = 0
        event.unlisted_since = None
        event.last_seen = now
        digest = content_hash(event)
        if digest != event.content_hash:
            event.content_hash = digest
            event.sequence += 1
            event.last_modified = now
            stats.updated += 1
            if not was_listed:
                stats.relisted += 1
        else:
            stats.unchanged += 1

    for event in missing:
        if not fresh and event.missing_count + 1 >= threshold and event.missing_count > 0:
            state.replay_blocked = True
            continue  # a replayed answer cannot be the read that confirms a show gone
        event.missing_count += 1
        if event.missing_count >= threshold and (fresh or threshold == 1):
            event.listed = False
            event.unlisted_since = today
            event.content_hash = content_hash(event)
            event.sequence += 1
            event.last_modified = now
            stats.unlisted += 1

    stats.removed += prune(state, spec, now, today)
    return stats


def prune(state: VenueState, spec: Spec, now: datetime, today: date) -> int:
    """Drop long-past events and unlisted ones whose notice period is over."""
    drop_after = spec.defaults.drop_unlisted_after_days
    cutoff = now - timedelta(days=PRUNE_AFTER_DAYS)
    removed = 0
    for uid, event in list(state.events.items()):
        ended = event.end or datetime.combine(event.end_day or event.day, datetime.max.time(), tzinfo=UTC)
        gone = ended < cutoff
        if not event.listed:
            expired = event.unlisted_since is not None and today > event.unlisted_since + timedelta(days=drop_after)
            gone = gone or expired or not _is_upcoming(event, now, today)
        if gone:
            del state.events[uid]
            removed += 1
    return removed
