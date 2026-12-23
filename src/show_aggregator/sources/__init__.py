"""Venue sources: each reads one venue's listing and returns ``RawEvent`` records."""

from __future__ import annotations

from ..spec import Venue
from . import html, ical, images, jsonld, squarespace, tribe
from .base import RunContext, SourceError, SourceResult

COLLECTORS = {
    "ical": ical.collect,
    "tribe": tribe.collect,
    "squarespace": squarespace.collect,
    "jsonld": jsonld.collect,
    "html": html.collect,
    "images": images.collect,
}


def collect(venue: Venue, ctx: RunContext) -> SourceResult:
    return COLLECTORS[venue.source.type](venue, ctx)


__all__ = ["RunContext", "SourceError", "SourceResult", "collect"]
