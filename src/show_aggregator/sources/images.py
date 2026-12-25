"""Shows published only as poster or flyer images, read by a vision-capable model."""

from __future__ import annotations

import hashlib
import io
import logging
import re
from dataclasses import dataclass
from datetime import timedelta
from functools import cached_property
from typing import Callable
from urllib.parse import urlsplit

from bs4 import Tag
from PIL import Image

from ..clean import absolute_link, html_to_text, make_soup, select_scope
from ..extract import PROMPT_VERSION, content_key
from ..fetch import FetchError, Page
from ..models import RawEvent
from ..spec import Venue
from .base import RunContext, SourceError, SourceResult, fetch_listing_pages
from .modelread import dedupe, in_window, open_cache, request_for, require_extractor, to_raw

log = logging.getLogger(__name__)

IMAGE_EXT = re.compile(r"\.(jpe?g|png|webp|gif|avif|bmp|tiff?)$", re.IGNORECASE)
SKIP_HINT = re.compile(r"(logo|icon|sprite|avatar|favicon|spacer|pixel|placeholder|loading)", re.IGNORECASE)
MAX_EDGE = 2576  # the largest long edge current Claude models read without downscaling
MAX_RAW_BYTES = 7 * 1024 * 1024  # stays under the API's 10 MB base64 limit per image
MAX_DOWNLOAD = 25 * 1024 * 1024
MAX_PIXELS = 40_000_000  # about six times the area a model reads at full detail
PASSTHROUGH = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp", "GIF": "image/gif"}


@dataclass
class ImageRef:
    url: str
    describe: Callable[[], str] = lambda: ""

    @cached_property
    def context(self) -> str:
        """Alt text and nearby text, worked out on first use: only the few images that are read need it."""
        return self.describe()


def _srcset_candidates(value: str) -> list[tuple[str, str]]:
    """(URL, descriptor) pairs of a srcset attribute, split the way browsers split it.

    A URL may contain commas (image CDNs put resize options there), so a comma
    ends a candidate only at the end of a URL or after its descriptor.
    """
    found: list[tuple[str, str]] = []
    position, length = 0, len(value)
    while position < length:
        while position < length and (value[position].isspace() or value[position] == ","):
            position += 1
        start = position
        while position < length and not value[position].isspace():
            position += 1
        url = value[start:position]
        if not url:
            break
        descriptor = ""
        if url.endswith(","):
            url = url.rstrip(",")
        else:
            end = value.find(",", position)
            end = length if end < 0 else end
            descriptor = value[position:end].strip()
            position = end
        if url:
            found.append((url, descriptor))
    return found


def _from_srcset(value: str | None) -> str | None:
    """The widest candidate in a srcset attribute."""
    best, best_width = None, -1.0
    for url, descriptor in _srcset_candidates(value or ""):
        width = 0.0
        if descriptor[-1:] in ("w", "x"):
            try:
                width = float(descriptor[:-1]) * (1000 if descriptor.endswith("x") else 1)
            except ValueError:
                width = 0.0
        if width > best_width:
            best, best_width = url, width
    return best


def _declared_small(img: Tag, minimum: int) -> bool:
    for attr in ("width", "height"):
        value = str(img.get(attr) or "")
        if value.isdigit() and int(value) < minimum // 2:
            return True
    return False


def _context(img: Tag, base_url: str) -> str:
    """Alt text plus the text of the nearest enclosing block, kept short."""
    pieces = []
    alt = str(img.get("alt") or "").strip()
    if alt:
        pieces.append(f"alt text: {alt}")
    for parent in img.parents:
        if not isinstance(parent, Tag) or parent.name in ("body", "html", "[document]"):
            break
        if parent.name in ("figure", "article", "li", "section", "div", "a", "p"):
            text = html_to_text(str(parent), base_url)
            if len(text) > 12:
                pieces.append(text[:400])
                break
    return "\n".join(pieces)


def find_images(page: Page, venue: Venue) -> list[ImageRef]:
    """Candidate flyer images on a page, in document order."""
    source = venue.source
    if page.media_type.startswith("image/"):
        # The source address is the flyer itself (a venue that posts one calendar image a month).
        return [ImageRef(url=page.url, describe=lambda: f"image address: {page.url}")]
    soup = make_soup(page.markup)
    refs: list[ImageRef] = []
    seen: set[str] = set()
    for scope in select_scope(soup, source.content_selector):
        for img in scope.select(source.image_selector):
            if not isinstance(img, Tag):
                continue
            if _declared_small(img, source.min_image_px):
                continue
            candidates = [
                _from_srcset(img.get("data-srcset")),  # type: ignore[arg-type]
                _from_srcset(img.get("srcset")),  # type: ignore[arg-type]
                img.get("data-src"),
                img.get("data-lazy-src"),
                img.get("data-original"),
                img.get("src"),
            ]
            # A thumbnail wrapped in a link to an image file: the link is the full-size flyer.
            link = img.find_parent("a")
            if isinstance(link, Tag) and IMAGE_EXT.search(urlsplit(str(link.get("href") or "")).path):
                candidates.insert(0, link.get("href"))
            url = next((u for c in candidates if (u := absolute_link(page.url, str(c) if c else None))), None)
            if not url or url in seen:
                continue
            path = urlsplit(url).path
            if path.lower().endswith(".svg") or SKIP_HINT.search(path.rsplit("/", 1)[-1]):
                continue
            seen.add(url)
            refs.append(ImageRef(url=url, describe=lambda img=img: _context(img, page.url)))
    return refs


def prepare_image(data: bytes, min_px: int) -> tuple[bytes, str] | None:
    """Validate an image and make it API-ready; None if it is too small to be a flyer.

    Supported formats within the size limits are passed through untouched to
    avoid a second round of lossy compression on small poster text. The
    dimensions are read from the file header and checked before any pixel is
    decoded, so a small file that declares an enormous canvas is refused
    rather than unpacked.
    """
    with Image.open(io.BytesIO(data)) as image:
        width, height = image.size
        if max(width, height) < min_px or min(width, height) < min_px // 2:
            return None
        if width * height > MAX_PIXELS:
            raise ValueError(f"image is {width}x{height} pixels: too large to decode safely")
        fmt = (image.format or "").upper()
        animated = getattr(image, "is_animated", False)
        if fmt in PASSTHROUGH and max(width, height) <= MAX_EDGE and len(data) <= MAX_RAW_BYTES and not animated:
            image.load()  # proves the file decodes before it is sent on
            return data, PASSTHROUGH[fmt]
        keep_alpha = image.mode in ("P", "LA", "RGBA") or "transparency" in image.info
        if image.mode in ("1", "P"):
            image = image.convert("RGBA" if keep_alpha else "RGB")  # palette images cannot be resampled smoothly
        if max(width, height) > MAX_EDGE:
            # thumbnail() shrinks in place and lets the JPEG decoder do the first halvings itself,
            # so the full-size bitmap is never held twice.
            image.thumbnail((MAX_EDGE, MAX_EDGE), Image.LANCZOS)
        frame = image.convert("RGBA" if keep_alpha else "RGB")
        buffer = io.BytesIO()
        if frame.mode == "RGBA":
            frame.save(buffer, format="PNG", optimize=True)
            if buffer.tell() <= MAX_RAW_BYTES:
                return buffer.getvalue(), "image/png"
            frame = frame.convert("RGB")
            buffer = io.BytesIO()
        frame.save(buffer, format="JPEG", quality=90)
        return buffer.getvalue(), "image/jpeg"


def collect(venue: Venue, ctx: RunContext) -> SourceResult:
    extractor = require_extractor(ctx)
    source = venue.source
    tz = ctx.spec.timezone_of(venue)
    today = ctx.today(venue)
    horizon = today + timedelta(days=ctx.spec.defaults.horizon_days)
    model_id = ctx.spec.llm.model_id(ctx.spec.tier_of(venue))
    result = SourceResult()
    cache = open_cache(venue, ctx)
    events: list[RawEvent] = []
    read = 0
    skipped = 0  # left unread because max_images flyers had been read
    unchecked = 0  # never looked at because the download allowance ran out
    downloads = 0
    max_downloads = source.max_images * 3  # small and unreadable images do not count as read, but still cost a request
    found_any = False
    try:
        pages = fetch_listing_pages(venue, ctx)
        result.note_listing(pages)
        for page in pages:
            result.pages += 1
            refs = find_images(page, venue)
            found_any = found_any or bool(refs)
            for ref in refs:
                if read >= source.max_images:
                    skipped += 1
                    continue
                if downloads >= max_downloads:
                    unchecked += 1
                    continue
                downloads += 1  # also for an address that is refused: checking it may have cost a name lookup
                if not ctx.fetcher.is_allowed(ref.url):
                    continue
                try:
                    if ref.url == page.url:  # the page is the image: it is in hand already
                        data = page.body
                    else:
                        data = ctx.fetcher.get(ref.url, accept="image/*", max_bytes=MAX_DOWNLOAD, robots=ctx.spec.robots_of(venue)).body
                    prepared = prepare_image(data, source.min_image_px)
                except FetchError as exc:
                    result.notes.append(f"image skipped: {exc}")
                    result.partial = True
                    continue
                except Exception as exc:  # Pillow raises many types for corrupt or hostile files
                    result.notes.append(f"image skipped ({ref.url}): unreadable ({type(exc).__name__})")
                    result.partial = True
                    continue
                if prepared is None:
                    continue
                payload, media_type = prepared
                read += 1
                request = request_for(venue, ctx, page.url)
                digest = hashlib.sha256(payload).hexdigest()
                key = content_key("image", PROMPT_VERSION, model_id, request.effort, request.hints or "", digest, ref.context)
                extracted = None if ctx.fresh_read else cache.get(key)
                if extracted is None:
                    extracted = extractor.extract_image(request, payload, media_type, ref.context)
                    cache.put(key, extracted)
                    result.llm_calls += 1
                else:
                    result.cache_hits += 1
                # Links printed on a flyer cannot be checked against page text, so they are not trusted.
                events.extend(raw for item in extracted.events if (raw := to_raw(item, tz, ref.context)) is not None)
    finally:
        cache.save()
    if not found_any:
        raise SourceError("no images matched on the listing page (check image_selector and content_selector)")
    narrow = "narrow image_selector or content_selector to the flyers, or raise max_images"
    if not read and unchecked:
        raise SourceError(
            f"none of the first {downloads} images on the page could be used as a flyer (too small, unreadable or at a refused address) "
            f"and {unchecked} more were not checked: {narrow}"
        )
    if not read:
        raise SourceError(f"none of the page's images were large enough to be flyers (min_image_px is {source.min_image_px})")
    if skipped:
        result.notes.append(f"{skipped} image(s) beyond max_images={source.max_images} were not read")
        result.partial = True
    if unchecked:
        result.notes.append(f"stopped after {downloads} image downloads; {unchecked} image(s) were not checked: {narrow}")
        result.partial = True
    kept, dropped = in_window(dedupe(events), today, horizon)
    if dropped:
        result.notes.append(f"{dropped} extracted event(s) fell outside the date window and were dropped")
    result.events = kept
    return result
