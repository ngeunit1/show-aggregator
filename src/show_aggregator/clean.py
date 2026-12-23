"""Reduce an HTML page to compact text a model can read cheaply.

Scripts, styling and navigation are dropped; headings, links, ``<time>``
values and image alt text are kept because they carry the event details.
"""

from __future__ import annotations

import re
from typing import Iterable
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup, NavigableString, Tag

DROP = {"script", "style", "noscript", "template", "svg", "canvas", "iframe", "nav", "footer", "head", "select", "option", "object", "embed", "link", "meta"}
BLOCK = {
    "address", "article", "aside", "blockquote", "br", "dd", "details", "div", "dl", "dt", "fieldset", "figcaption",
    "figure", "form", "h1", "h2", "h3", "h4", "h5", "h6", "header", "hr", "li", "main", "ol", "p", "pre", "section",
    "summary", "table", "tbody", "thead", "tr", "ul",
}
HEADINGS = {"h1": "#", "h2": "##", "h3": "###", "h4": "####", "h5": "####", "h6": "####"}
_SPACES = re.compile(r"[ \t\r\f\v\u00a0]+")


def make_soup(html: str | bytes) -> BeautifulSoup:
    return BeautifulSoup(html, "lxml")


def select_scope(soup: BeautifulSoup, selector: str | None) -> list[Tag]:
    """The elements to read: those matching ``selector``, else the body."""
    if selector:
        found = [el for el in soup.select(selector) if isinstance(el, Tag)]
        if found:
            # Drop matches nested inside other matches so nothing is read twice.
            return [el for el in found if not any(other is not el and other in el.parents for other in found)]
    body = soup.body or soup
    return [body]


def absolute_link(base_url: str, href: str | None) -> str | None:
    if not href:
        return None
    href = href.strip()
    if not href or href.startswith(("#", "javascript:", "mailto:", "tel:", "sms:", "data:")):
        return None
    url = urljoin(base_url, href)
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    return url.split("#", 1)[0] if parts.fragment else url


_ONE_LETTER_WORDS = {"a", "i"}
_TIGHT = {"sup", "sub"}  # ordinals and footnote marks belong to the word before them
_CLOSING = set(",.;:!?)]}%\u2019\u201d'\"")  # punctuation that belongs to the word before it
_OPENING = set("([{$#@/\u2018\u201c'\"-")  # and to the word after it


def _one_character(tag: Tag) -> str:
    """The tag's text if it holds exactly one visible character and nothing else, else ""."""
    if len(tag.contents) == 1 and type(tag.contents[0]) is NavigableString:
        text = str(tag.contents[0]).strip()
        return text if len(text) == 1 else ""
    return ""


def _continues(element: Tag, following: str) -> bool:
    """Whether ``following`` carries on the word or number a one-character element began.

    Sites style a first letter on its own ("J" + "eremy Pelt") and set numbers
    one digit per element ("1" + "8"). "A" and "I" are words by themselves.
    """
    one = _one_character(element)
    first = following[:1]
    if not one or not first:
        return False
    if one.isdigit():
        return first.isdigit()
    return one.isalpha() and one.lower() not in _ONE_LETTER_WORDS and first.islower()


def _walk(node: Tag, base_url: str, out: list[str]) -> None:
    # A browser puts no space around an inline element, but pages rely on their stylesheet to
    # set neighbouring pieces apart: "<span>January 1</span><span>8 PM</span>" must not read as
    # "January 18 PM", nor "Doors<em>7</em>" as "Doors7". So an inline element is set off by a
    # space from text or another inline element that touches it, except where it plainly sits
    # inside a word: a styled first letter, digits set one by one, "8<sup>th</sup>", <wbr>.
    before: Tag | str | None = None  # what the next piece would touch: an inline element, text, or neither
    for child in node.children:
        if isinstance(child, NavigableString):
            text = str(child) if type(child) is NavigableString else ""  # skip comments, CDATA, doctype
            if text:
                if isinstance(before, Tag) and not text[0].isspace() and text[0] not in _CLOSING and not _continues(before, text):
                    out.append(" ")
                out.append(text)
                before = text
            continue
        if not isinstance(child, Tag):
            continue
        name = (child.name or "").lower()
        if name == "wbr":
            # A permitted line break inside a word: no text and no gap. The parser does not know
            # the tag is empty and may nest what follows inside it, so its content is still read.
            _walk(child, base_url, out)
            before = None
            continue
        touching, before = before, None
        if name in DROP or child.get("hidden") is not None or child.get("aria-hidden") == "true":
            # An icon or hidden label between two pieces of text separates them on screen.
            out.append(" ")
            continue
        if name == "img":
            alt = (child.get("alt") or "").strip()
            out.append(f" (image: {alt}) " if len(alt) > 3 else " ")
            continue
        if name == "a":
            inner: list[str] = []
            _walk(child, base_url, inner)
            text = _SPACES.sub(" ", "".join(inner).replace("\n", " ")).strip()
            url = absolute_link(base_url, child.get("href"))
            if text and url:
                out.append(f" [{text}]({url}) ")
            elif text:
                out.append(f" {text} ")
            continue
        if name == "time":
            inner = []
            _walk(child, base_url, inner)
            text = "".join(inner).strip()
            stamp = (child.get("datetime") or "").strip()
            out.append(f" {text} {{{stamp}}} " if stamp and stamp not in text else f" {text} ")
            continue
        if name in ("td", "th"):
            _walk(child, base_url, out)
            out.append(" | ")
            continue
        if name in BLOCK:
            out.append("\n")
            if name in HEADINGS:
                out.append(HEADINGS[name] + " ")
            _walk(child, base_url, out)
            out.append("\n")
            continue
        if name not in _TIGHT:
            if isinstance(touching, Tag) and not _continues(touching, next(child.stripped_strings, "")):
                out.append(" ")
            elif isinstance(touching, str) and not touching[-1].isspace() and touching[-1] not in _OPENING:
                out.append(" ")
        _walk(child, base_url, out)
        before = child


def _tidy(lines: Iterable[str]) -> str:
    result: list[str] = []
    previous = None
    for line in lines:
        line = _SPACES.sub(" ", line).strip(" |")
        line = line.strip()
        if not line or line == previous:
            continue
        result.append(line)
        previous = line
    return "\n".join(result)


def html_to_text(html: str | bytes, base_url: str, selector: str | None = None) -> str:
    """Compact, link-preserving text of a page (or of the selected part)."""
    soup = make_soup(html)
    parts: list[str] = []
    for scope in select_scope(soup, selector):
        _walk(scope, base_url, parts)
        parts.append("\n")
    return _tidy("".join(parts).split("\n"))


def page_title(html: str | bytes) -> str | None:
    soup = make_soup(html)
    if soup.title and soup.title.string:
        return _SPACES.sub(" ", soup.title.string).strip() or None
    return None


_STRUCTURE = re.compile(r'\\.|["{}\[\]]')


def _record_end(line: str, low: int, high: int) -> int:
    """Where the least deeply nested object closes between ``low`` and ``high``, or 0.

    In page data written on one line, records hold objects of their own, so
    the last "}," before the limit is often inside a record. The closing brace
    that sits least deep within reach is the end of a whole one.
    """
    depth = 0
    in_string = False
    best: tuple[int, int] | None = None
    for match in _STRUCTURE.finditer(line, 0, high):
        token = match.group(0)
        if token[0] == "\\":
            continue  # an escaped character, most often a quote inside a string
        if token == '"':
            in_string = not in_string
        elif in_string:
            continue
        elif token in "{[":
            depth += 1
        else:
            depth -= 1
            cut = match.end()
            if token == "}" and cut >= low:
                if line[cut : cut + 1] == ",":
                    cut += 1
                if cut <= high and (best is None or depth <= best[0]):
                    best = (depth, cut)
    return best[1] if best else 0


def _cut_point(line: str, limit: int) -> int:
    """Where to cut an over-long line: after a record or word boundary near the limit if there is one."""
    low = int(limit * 0.6)
    cut = _record_end(line, low, limit)
    if cut:
        return cut
    for separator in ("},", "}", ";", ",", " "):
        index = line.rfind(separator, low, limit - len(separator) + 1)
        if index > 0:
            return index + len(separator)
    return limit


def chunk_text(text: str, limit: int) -> list[str]:
    """Split text on line boundaries into pieces of at most ``limit`` characters.

    Nothing is dropped: a single line longer than the limit (minified page data)
    is cut too, between records where possible.
    """
    if len(text) <= limit:
        return [text] if text else []
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for line in text.split("\n"):
        while len(line) > limit:
            if current:
                chunks.append("\n".join(current))
                current, size = [], 0
            cut = _cut_point(line, limit)
            chunks.append(line[:cut])
            line = line[cut:]
        if size + len(line) + 1 > limit and current:
            chunks.append("\n".join(current))
            current, size = [], 0
        current.append(line)
        size += len(line) + 1
    if current:
        chunks.append("\n".join(current))
    return chunks


SCRIPT_CUT_NOTE = "[the page's script data continues beyond this point and was not read]"
_WHOLE_RECORD = 200  # a repeated line at least this long is a duplicated data block, not a repeated field


def script_text(html: str | bytes, pattern: str, limit: int = 2_000_000) -> str:
    """Inline scripts whose content matches ``pattern``.

    Some sites keep their listing in page data rather than markup, often
    repeated once per calendar view: a long line seen before is dropped. Short
    lines are always kept, because in multi-line records the same field value
    (a time, a closing brace) legitimately recurs. If the data exceeds
    ``limit`` the result ends with ``SCRIPT_CUT_NOTE``.
    """
    matcher = re.compile(pattern)
    seen: set[str] = set()
    lines: list[str] = []
    size = 0
    for script in make_soup(html).find_all("script"):
        if script.get("src"):
            continue
        body = script.string or script.get_text() or ""
        if not body or not matcher.search(body):
            continue
        for line in body.splitlines():
            line = _SPACES.sub(" ", line).strip()
            if not line:
                continue
            if len(line) >= _WHOLE_RECORD:
                key = line.rstrip(",; ")  # the last copy in a list lacks the trailing comma
                if key in seen:
                    continue
                seen.add(key)
            size += len(line) + 1
            if size > limit:
                lines.append(SCRIPT_CUT_NOTE)
                return "\n".join(lines)
            lines.append(line)
    return "\n".join(lines)


_MARKDOWN_LINK = re.compile(r"\[([^\]]+)\]\((?:https?://[^)\s]+)\)")


def plain_text(html: str | None) -> str | None:
    """Flatten a fragment of HTML (or plain text) to one line of readable prose."""
    if not html:
        return None
    text = make_soup(f"<div>{html}</div>").get_text(" ") if "<" in html else html
    text = _MARKDOWN_LINK.sub(r"\1", text)
    text = _SPACES.sub(" ", text.replace("\n", " ")).strip()
    return text or None


def shorten(text: str | None, limit: int = 500) -> str | None:
    """Trim long text at a sentence or word boundary."""
    if not text or len(text) <= limit:
        return text
    cut = text[:limit]
    stop = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    if stop >= limit // 2:
        return cut[: stop + 1]
    return cut[: cut.rfind(" ")].rstrip(" ,;:-") + "..." if " " in cut else cut
