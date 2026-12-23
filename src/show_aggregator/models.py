"""Event data models shared by every stage of the pipeline.

``RawEvent`` is what a source hands back: one listing, with timezone-aware
datetimes. ``Event`` is the canonical record kept in the store and rendered
into feeds.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import date, datetime
from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

EventStatus = Literal["scheduled", "cancelled", "postponed", "sold_out"]


class RawEvent(BaseModel):
    """One listing as read from a venue source."""

    model_config = ConfigDict(extra="forbid")

    title: str
    day: date
    """Venue-local calendar date the event starts on."""
    start: datetime | None = None
    """Timezone-aware start. ``None`` means no time was given (all-day)."""
    end: datetime | None = None
    end_day: date | None = None
    """Last local day of a multi-day all-day event (inclusive)."""
    doors: datetime | None = None
    all_day: bool = False
    price: str | None = None
    url: str | None = None
    ticket_url: str | None = None
    description: str | None = None
    categories: list[str] = Field(default_factory=list)
    age: str | None = None
    room: str | None = None
    image_url: str | None = None
    status: EventStatus | None = None
    """What the source itself says. ``None`` means it gave no status (the title is then checked for a banner)."""
    source_id: str | None = None
    """The source's own stable identifier for this event, when it has one."""


class Event(BaseModel):
    """Canonical stored event."""

    model_config = ConfigDict(extra="ignore")

    uid: str
    venue_id: str
    source_id: str | None = None
    key: str
    """Hash of venue, local day and normalized title at last sighting."""

    title: str
    day: date
    start: datetime | None = None
    """UTC start, or ``None`` for an all-day event."""
    end: datetime | None = None
    end_day: date | None = None
    doors: datetime | None = None
    all_day: bool = False
    price: str | None = None
    url: str | None = None
    ticket_url: str | None = None
    description: str | None = None
    categories: list[str] = Field(default_factory=list)
    age: str | None = None
    room: str | None = None
    image_url: str | None = None
    status: EventStatus = "scheduled"

    listed: bool = True
    """False once the event has gone missing from the venue's listing."""
    missing_count: int = 0
    unlisted_since: date | None = None

    first_seen: datetime
    last_seen: datetime
    last_modified: datetime
    sequence: int = 0
    content_hash: str = ""


_WS = re.compile(r"\s+")


def clean_text(value: str | None) -> str | None:
    """Collapse whitespace and drop control characters; empty becomes None."""
    if value is None:
        return None
    value = "".join(ch for ch in value if ch in "\n\t" or unicodedata.category(ch)[0] != "C")
    value = _WS.sub(" ", value).strip()
    return value or None


_ACCENT_FOLDED = ("LATIN", "GREEK", "CYRILLIC")


def _fold_accents(text: str) -> str:
    """Drop accents from Latin, Greek and Cyrillic letters only.

    In other scripts the combining marks carry meaning (Japanese voicing,
    Indic and Thai vowel signs), so they are kept.
    """
    out: list[str] = []
    foldable = False
    for ch in unicodedata.normalize("NFKD", text):
        if unicodedata.combining(ch):
            if not foldable:
                out.append(ch)
            continue
        foldable = unicodedata.name(ch, "").startswith(_ACCENT_FOLDED)
        out.append(ch)
    return unicodedata.normalize("NFKC", "".join(out))


@lru_cache(maxsize=16384)
def normalize_title(title: str) -> str:
    """Lowercased, accent-folded, punctuation-free title used for matching.

    A title with nothing but symbols ("!!!", "+/-") keeps them, so that two
    such titles are still told apart.
    """
    folded = _fold_accents(title).casefold()
    spaced = "".join(" " if unicodedata.category(ch)[0] in "PSZC" else ch for ch in folded)
    return " ".join(spaced.split()) or " ".join(title.casefold().split())


def event_key(venue_id: str, day: date, title: str) -> str:
    raw = f"{venue_id}|{day.isoformat()}|{normalize_title(title)}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
