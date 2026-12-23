"""Polite HTTP fetching, with an optional headless-browser path.

A venue page must not be able to steer the crawler at loopback or
private-network addresses. Every URL, each redirect hop and every link found
inside a page is checked before it is requested, and the connection itself is
made only to an address vetted at that moment (see :mod:`netguard`), for plain
requests and for everything the headless browser loads.
"""

from __future__ import annotations

import codecs
import ipaddress
import logging
import re
import socket
import time
from dataclasses import dataclass
from functools import cached_property, lru_cache
from html import escape
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit

import httpx

from .netguard import Deadline, GuardProxy, pinned_transport
from .robots import Rules
from .spec import BrowserOptions

log = logging.getLogger(__name__)

MAX_REDIRECTS = 6
RETRY_STATUS = {429, 500, 502, 503, 504}
DEFAULT_MAX_BYTES = 20 * 1024 * 1024
RENDER_BUDGET_FACTOR = 3
"""One browser page may take this many request timeouts in all, whatever the page's own scripts do."""
EXCHANGE_BUDGET_FACTOR = 4
"""One request and its response may take this many request timeouts."""
CALL_BUDGET_FACTOR = 2
"""One ``get()``, with all its redirects and retries, may take this many exchange budgets."""
HEADER_ALLOWANCE = 256 * 1024
"""Bytes a response may spend on its status line and headers on top of the body limit."""
ROBOTS_MAX_BYTES = 512 * 1024
"""How much of a robots.txt is read; RFC 9309 asks for at least 500 KiB."""
_TEXT_CODECS = re.compile(
    r"utf-8(-sig)?|utf-(16|32)(-[lb]e)?|ascii|iso8859-\d+|cp125\d|cp437|cp850|cp866|cp874|cp932|cp949|cp950|koi8-[rtu]|mac-\w+"
    r"|shift_jis(_2004|x0213)?|euc_jp|euc_kr|iso2022_(jp|kr)|gb2312|gbk|gb18030|big5(hkscs)?|johab|tis-620"
)
"""Codecs a page may name as its charset. Python also has "codecs" that are no page encoding
at all, and one of them (punycode) takes time that grows with the square of the input."""


def text_codec(name: str) -> str:
    """The codec to decode a page with when its server names ``name``: that one if it is a page encoding, else UTF-8."""
    try:
        canonical = codecs.lookup(name.strip()).name
    except (LookupError, ValueError):
        return "utf-8"
    return canonical if _TEXT_CODECS.fullmatch(canonical) else "utf-8"


class FetchError(Exception):
    """A page could not be retrieved. ``status`` is the HTTP status when the server answered with an error."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class Page:
    url: str
    status: int
    content_type: str
    body: bytes
    rendered: bool = False

    @cached_property
    def text(self) -> str:
        charset = "utf-8"
        for part in self.content_type.split(";")[1:]:
            name, _, value = part.strip().partition("=")
            if name.lower() == "charset" and value:
                charset = text_codec(value.strip("\"' "))
        try:
            return self.body.decode(charset, errors="replace")
        except (LookupError, ValueError):
            return self.body.decode("utf-8", errors="replace")

    @property
    def media_type(self) -> str:
        return self.content_type.split(";")[0].strip().lower()

    @property
    def markup(self) -> str | bytes:
        """What to hand an HTML parser: decoded text when the server named a charset, else raw bytes to sniff."""
        return self.text if "charset=" in self.content_type.lower() else self.body


def _resolve(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return sorted({info[4][0] for info in infos})


@lru_cache(maxsize=512)
def _cached_resolve(host: str) -> tuple[str, ...]:
    return tuple(_resolve(host))


_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_V4_COMPATIBLE = ipaddress.ip_network("::/96")


def is_public_address(value: str | ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Whether an address is one on the public internet.

    ``is_global`` alone lets through the old IPv6 site-local range and the
    IPv6 forms that carry an IPv4 address inside them, which can lead back to
    a private IPv4 host.
    """
    ip = ipaddress.ip_address(value.split("%")[0]) if isinstance(value, str) else value
    if not ip.is_global or ip.is_multicast:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.is_site_local or ip in _V4_COMPATIBLE:
            return False
        inner = ip.ipv4_mapped or ip.sixtofour or (ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF) if ip in _NAT64 else None)
        if inner is not None and not is_public_address(inner):
            return False
    return True


def name_is_possible(host: str) -> bool:
    """Whether ``host`` could be a DNS name at all: at most 253 characters, labels of at most 63.

    Checked before any lookup, because turning an over-long international name
    into its ASCII form takes time that grows with the square of its length.
    """
    return 0 < len(host) <= 253 and all(len(label) <= 63 for label in host.rstrip(".").split("."))


def host_is_public(host: str, resolver: Callable[[str], Any] = _cached_resolve) -> bool:
    """True when every address the host resolves to is globally routable."""
    host = host.strip("[]")
    try:
        addresses = [ipaddress.ip_address(host)]
    except ValueError:
        if not name_is_possible(host):
            return False
        try:
            addresses = [ipaddress.ip_address(a.split("%")[0]) for a in resolver(host)]
        except (OSError, ValueError):
            return False
    return bool(addresses) and all(is_public_address(addr) for addr in addresses)


def same_site(url: str, other: str) -> bool:
    """True when both URLs share a host, ignoring a leading ``www.``."""

    def host(value: str) -> str:
        name = (urlsplit(value).hostname or "").lower()
        return name[4:] if name.startswith("www.") else name

    a, b = host(url), host(other)
    return bool(a) and (a == b or a.endswith("." + b) or b.endswith("." + a))


MAX_FRAMES = 12
MAX_FRAME_CHARS = 2_000_000


def _present(frame: Any, selector: str, timeout_ms: int) -> bool:
    try:
        frame.locator(selector).first.wait_for(state="attached", timeout=max(1, timeout_ms))
    except Exception:  # not there in time, or the frame vanished or navigated mid-check
        return False
    return True


def _frame_with(page: Any, selector: str, timeout_ms: int) -> Any | None:
    """The first frame of the page (main frame first) that contains ``selector``, waiting up to ``timeout_ms``.

    Every check carries its own timeout and the deadline is consulted before
    each one, so neither a script that never yields nor a page stuffed with
    frames can hold the crawl up. Only the frames whose content is read
    (the main one and the first ``MAX_FRAMES``) are searched.
    """
    deadline = time.monotonic() + timeout_ms / 1000
    first_pass = True
    while True:
        for frame in page.frames[: MAX_FRAMES + 1]:
            left_ms = int((deadline - time.monotonic()) * 1000)
            if left_ms <= 0 and not first_pass:
                return None
            if _present(frame, selector, max(1, min(300, left_ms)) if left_ms > 0 else 50):
                return frame
        first_pass = False
        if time.monotonic() >= deadline:
            return None


_OUTER_HTML = "(e, limit) => { const html = e.outerHTML; return html.length > limit ? html.length : html; }"
_INNER_HTML = "(e, limit) => e.innerHTML.slice(0, limit)"


def _with_frames(
    page: Any,
    allowed: Callable[[str], bool] = lambda url: True,
    timeout_ms: int = 15000,
    max_chars: int = DEFAULT_MAX_BYTES,
    left: Callable[[int], int] | None = None,
) -> str:
    """The page's DOM with the content of its embedded frames appended.

    Ticketing and calendar widgets usually live in an iframe, whose content is
    not part of the outer document. A frame that ended up at an address the
    crawler may not read is left out. The sizes are checked inside the page,
    before anything is handed over, and ``left`` (milliseconds still allowed
    for a step, raising once the page's time is used up) bounds the frames too:
    a page whose frames could not all be read in time is not returned at all.
    """
    html = page.locator("html").evaluate(_OUTER_HTML, max_chars, timeout=timeout_ms)
    if not isinstance(html, str):
        raise FetchError(f"{getattr(page, 'url', 'the page')}: rendered page larger than {max_chars} characters")
    extra: list[str] = []
    for frame in page.frames[1 : MAX_FRAMES + 1]:
        # The time is checked before anything is done for a frame. Running out here fails the
        # page: handing back a page without some of its frames would pass for a whole listing.
        wait_ms = min(left(5000), timeout_ms) if left else min(timeout_ms, 5000)
        address = frame.url or ""
        if address.startswith(("http://", "https://")) and not allowed(address):
            log.warning("skipping embedded frame at %s: not a public address", address)
            continue
        try:
            inner = frame.locator("body").evaluate(_INNER_HTML, MAX_FRAME_CHARS, timeout=wait_ms)
        except Exception:
            continue
        if isinstance(inner, str) and inner.strip():
            source = escape(address, quote=True)
            extra.append(f'<div data-embedded-frame="{source}">{inner[:MAX_FRAME_CHARS]}</div>')
    if not extra:
        return html
    block = "\n".join(extra)
    head, closing, tail = html.rpartition("</body>")
    return f"{head}{block}{closing}{tail}" if closing else html + block


class Fetcher:
    def __init__(
        self,
        *,
        user_agent: str,
        delay: float = 1.0,
        timeout: float = 30.0,
        allow_private: bool = False,
        max_bytes: int = DEFAULT_MAX_BYTES,
        retries: int = 3,
        backoff: float = 3.0,
        respect_robots: bool = True,
        browser_timezone: str | None = None,
        transport: httpx.BaseTransport | None = None,
        resolver: Callable[[str], Any] = _cached_resolve,
        connect_resolver: Callable[[str], list[str]] = _resolve,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.user_agent = user_agent
        self.delay = delay
        self.timeout = timeout
        self.allow_private = allow_private
        self.max_bytes = max_bytes
        self.retries = retries
        self.backoff = backoff
        self.respect_robots = respect_robots
        self.browser_timezone = browser_timezone
        self._robots: dict[str, Rules | None] = {}
        self._public_hosts: dict[str, bool] = {}
        self._resolver = resolver
        self._connect_resolver = connect_resolver
        self._sleep = sleep
        self._last_request: dict[str, float] = {}
        self._deadline = Deadline()
        self._client = httpx.Client(
            headers={"User-Agent": user_agent, "Accept-Language": "en-US,en;q=0.8"},
            timeout=timeout,
            follow_redirects=False,
            transport=transport or pinned_transport(self.vet, self._deadline),
        )
        self._playwright: Any = None
        self._browser: Any = None
        self._proxy: GuardProxy | None = None
        self.request_count = 0

    # -- safety ----------------------------------------------------------
    def check_url(self, url: str) -> None:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise FetchError(f"refusing non-http URL {url!r}")
        if self.allow_private:
            return
        # One lookup per host and run, failures included: a page that names one slow or dead
        # host a hundred times costs one wait, not a hundred. The connection itself is vetted
        # again when it is opened (see ``vet``), so a stale verdict here lets nothing through.
        host = parts.hostname
        if host not in self._public_hosts:
            if len(self._public_hosts) >= 4096:
                self._public_hosts.clear()
            self._public_hosts[host] = host_is_public(host, self._resolver)
        if not self._public_hosts[host]:
            shown = url if len(url) <= 200 else url[:200] + "..."
            raise FetchError(f"refusing {shown!r}: host is not a public internet address")

    def is_allowed(self, url: str) -> bool:
        try:
            self.check_url(url)
        except FetchError:
            return False
        return True

    def _literal_refused(self, url: str) -> bool:
        """True for an http(s) URL whose host is written as an address the crawler may not reach."""
        if self.allow_private or not url.startswith(("http://", "https://")):
            return False
        try:
            host = urlsplit(url).hostname or ""
            return not is_public_address(ipaddress.ip_address(host.strip("[]")))
        except ValueError:
            return False  # a name, or not a URL at all: the guard proxy decides

    def vet(self, host: str) -> list[str]:
        """Resolve ``host`` now and return its addresses, refusing a host with any non-public address.

        Called at the moment a connection is opened, and the connection then
        goes to one of the returned addresses, so a name that answers
        differently from one lookup to the next gains nothing.
        """
        host = host.strip("[]")
        try:
            ipaddress.ip_address(host)
            addresses = [host]
        except ValueError:
            if not name_is_possible(host):
                raise FetchError(f"{host[:80]}: not a possible host name")
            try:
                addresses = list(self._connect_resolver(host))
            except (OSError, ValueError) as exc:
                raise FetchError(f"{host}: name lookup failed ({exc})") from exc
        if not addresses:
            raise FetchError(f"{host}: name lookup returned no address")
        if not self.allow_private:
            for address in addresses:
                if not is_public_address(address):
                    raise FetchError(f"refusing to connect to {host}: it resolves to {address}, which is not a public internet address")
        # IPv4 first: a host without a working IPv6 route would otherwise wait on each IPv6 address in turn.
        return sorted(addresses, key=lambda address: (":" in address, address))

    # -- robots.txt -----------------------------------------------------
    def _robots_for(self, url: str, until: float | None = None) -> Rules | None:
        """The rules of the URL's site, fetched once a run. ``until`` is when the caller's own time ends."""
        parts = urlsplit(url)
        origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self._robots:
            rules: Rules | None = None
            own = time.monotonic() + self.timeout * EXCHANGE_BUDGET_FACTOR
            try:
                page = self._request_once(
                    f"{origin}/robots.txt", {"Accept": "text/plain,*/*;q=0.5"}, ROBOTS_MAX_BYTES, until=min(own, until or own), truncate=True
                )
                # A "not found" page served with status 200 is no rules file. That is judged by
                # what the body is, not by its declared type: generated rules files are often
                # served as text/html.
                is_page = page.body.lstrip(b"\xef\xbb\xbf \t\r\n")[:200].lower().startswith((b"<!doctype", b"<html", b"<head", b"<body", b"<?xml"))
                if page.status == 200 and not is_page:
                    # RFC 9309: the file is UTF-8 whatever the server's default charset header says.
                    rules = Rules.parse(page.body.decode("utf-8-sig", errors="replace"))
                elif page.status >= 500:
                    # RFC 9309: a robots.txt that errors on the server side means "do not crawl for now".
                    rules = Rules.deny_all()
                # Any other answer (404, 403, an HTML page) means the site publishes no rules.
            except (httpx.HTTPError, FetchError):
                if until is not None and time.monotonic() >= until:
                    # The caller ran out of time, which says nothing about the rules: no verdict is kept.
                    raise FetchError(f"{origin}/robots.txt: reading the site's rules took the rest of the time allowed") from None
                rules = None  # unreachable: the page request itself will report the problem
            self._robots[origin] = rules
        return self._robots[origin]

    def check_robots(self, url: str, until: float | None = None) -> None:
        rules = self._robots_for(url, until)
        if rules is not None and not rules.allows(self.user_agent, url):
            raise FetchError(f"{url}: disallowed by the site's robots.txt")

    # -- plain http ------------------------------------------------------
    def _throttle(self, host: str) -> None:
        if self.delay <= 0:
            return
        last = self._last_request.get(host)
        if last is not None:
            wait = self.delay - (time.monotonic() - last)
            if wait > 0:
                self._sleep(wait)

    def _request_once(
        self, url: str, headers: dict[str, str], limit: int, *, until: float | None = None, robots: bool = False, truncate: bool = False
    ) -> Page:
        """One GET with its redirects. ``until`` is when the caller's whole allowance of time ends.

        With ``robots`` every place a redirect leads to is checked against that
        site's robots.txt. With ``truncate`` a body over ``limit`` is cut there
        instead of being refused.
        """
        current = url
        for hop in range(MAX_REDIRECTS + 1):
            self.check_url(current)
            if robots and hop:
                self.check_robots(current, until)
            host = urlsplit(current).hostname or ""
            self._throttle(host)
            self.request_count += 1
            # One budget of time and bytes for the whole exchange (connecting, TLS, headers, body),
            # enforced on every socket read. The checks in the body loop below bound the decoded
            # size, and cover transports that have no socket.
            budget = self.timeout * EXCHANGE_BUDGET_FACTOR
            if until is not None:
                budget = min(budget, until - time.monotonic())
                if budget <= 0:
                    raise FetchError(f"{url}: gave up: its redirects and retries used up the time allowed for one request")
            self._deadline.start(budget, limit * (2 if truncate else 1) + HEADER_ALLOWANCE)
            try:
                with self._client.stream("GET", current, headers=headers) as response:
                    self._last_request[host] = time.monotonic()
                    if response.status_code in (301, 302, 303, 307, 308):
                        location = response.headers.get("location")
                        if not location:
                            raise FetchError(f"{current}: redirect without a Location header")
                        current = urljoin(current, location)
                        continue
                    # One layer of compression bounds how far a chunk can expand; several stacked
                    # layers do not, and no honest server sends them.
                    codings = [c for c in response.headers.get_list("content-encoding", split_commas=True) if c.strip().lower() != "identity"]
                    if len(codings) > 1:
                        raise FetchError(f"{current}: response compressed {len(codings)} times over; refusing to unpack it")
                    chunks: list[bytes] = []
                    size = 0
                    give_up = time.monotonic() + budget  # the per-read timeout alone lets a drip-feed run forever
                    for chunk in response.iter_bytes():
                        size += len(chunk)
                        if size > limit or response.num_bytes_downloaded > limit:
                            if truncate:
                                kept = (b"".join(chunks) + chunk)[:limit]
                                chunks = [kept[: kept.rfind(b"\n") + 1]]  # whole lines only
                                break
                            raise FetchError(f"{current}: response larger than {limit} bytes")
                        if time.monotonic() > give_up:
                            raise FetchError(f"{current}: response took longer than {budget:.0f}s to arrive")
                        chunks.append(chunk)
                    return Page(
                        url=current,
                        status=response.status_code,
                        content_type=response.headers.get("content-type", ""),
                        body=b"".join(chunks),
                    )
            except httpx.HTTPError as exc:
                # A spent budget is final: trying again would only spend it again.
                if self._deadline.exceeded == "size":
                    raise FetchError(f"{current}: response larger than {limit} bytes") from exc
                if self._deadline.out_of_time():
                    raise FetchError(f"{current}: response took longer than {budget:.0f}s to arrive") from exc
                raise
            finally:
                self._deadline.clear()
                self._last_request[host] = time.monotonic()
        raise FetchError(f"{url}: more than {MAX_REDIRECTS} redirects")

    def get(
        self, url: str, *, accept: str | None = None, max_bytes: int | None = None, ok_only: bool = True, robots: bool | None = None
    ) -> Page:
        """GET a URL, following redirects, retrying transient failures.

        ``robots`` says whether robots.txt is consulted; left out, the
        fetcher's own setting applies. ``robots=False`` is for feeds a site
        publishes for programs to read (a calendar subscription is not a crawl).
        """
        headers = {"Accept": accept or "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8"}
        limit = max_bytes or self.max_bytes
        use_robots = self.respect_robots if robots is None else robots
        self.check_url(url)
        if use_robots:
            self.check_robots(url)  # a request of its own, with a budget of its own
        # One allowance of time for the whole call: without it a server that keeps every exchange
        # just inside its budget could multiply that by the redirects and again by the retries.
        # Reading the rules of a site a redirect leads to comes out of the same allowance.
        until = time.monotonic() + self.timeout * EXCHANGE_BUDGET_FACTOR * CALL_BUDGET_FACTOR
        last_error = "no attempt made"
        for attempt in range(self.retries + 1):
            if attempt:
                if time.monotonic() + self.backoff * attempt >= until:
                    break
                self._sleep(self.backoff * attempt)
            try:
                page = self._request_once(url, headers, limit, until=until, robots=use_robots)
            except httpx.HTTPError as exc:
                last_error = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                continue
            if page.status in RETRY_STATUS and attempt < self.retries:
                last_error = f"HTTP {page.status}"
                continue
            if ok_only and page.status >= 400:
                raise FetchError(f"{url}: HTTP {page.status}", status=page.status)
            return page
        raise FetchError(f"{url}: {last_error}")

    # -- headless browser ------------------------------------------------
    def _ensure_browser(self) -> Any:
        if self._browser is not None:
            return self._browser
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise FetchError(
                "this venue needs a browser, but Playwright is not installed "
                "(install the 'browser' extra and run `playwright install chromium`)"
            ) from exc
        try:
            options: dict[str, Any] = {"headless": True, "args": ["--force-webrtc-ip-handling-policy=disable_non_proxied_udp"]}
            if not self.allow_private:
                # Chromium resolves names and follows redirects itself. Sending all of its traffic
                # (loopback included) through the guard proxy puts every hop under the same rule.
                self._proxy = GuardProxy(self.vet)
                options["proxy"] = {"server": self._proxy.start(), "bypass": "<-loopback>"}
            self._playwright = sync_playwright().start()
            self._browser = self._playwright.chromium.launch(**options)
        except Exception as exc:  # Playwright raises its own Error type
            self._stop_browser()
            raise FetchError(f"could not start headless Chromium: {str(exc).splitlines()[0]}") from exc
        return self._browser

    def render(
        self, url: str, options: BrowserOptions | None = None, *, robots: bool | None = None, timezone: str | None = None
    ) -> Page:
        """Load a page in headless Chromium and return the rendered DOM.

        ``timezone`` is the venue's zone: pages that print times with the
        browser's clock then show the venue's local time.
        """
        options = options or BrowserOptions()
        use_robots = self.respect_robots if robots is None else robots
        self.check_url(url)
        if use_robots:
            self.check_robots(url)
        browser = self._ensure_browser()
        host = urlsplit(url).hostname or ""
        self._throttle(host)
        self.request_count += 1
        refused_before = len(self._proxy.refused) if self._proxy else 0
        budget = self.timeout * RENDER_BUDGET_FACTOR
        deadline = time.monotonic() + budget
        timeout_ms = int(self.timeout * 1000)
        step_ms = min(timeout_ms, 15000)

        def left(cap_ms: int) -> int:
            """Milliseconds a step may take: its own cap, or whatever remains of the page's budget."""
            remaining = int((deadline - time.monotonic()) * 1000)
            if remaining <= 0:
                raise FetchError(f"{url}: the page took longer than {budget:.0f}s to load and read")
            return min(cap_ms, remaining)

        # The browser keeps its own User-Agent (it says HeadlessChrome), which is the honest one for this path.
        # Service workers are blocked so that every request passes through the guard below.
        context = browser.new_context(locale="en-US", timezone_id=timezone or self.browser_timezone, service_workers="block")
        try:

            def guard(route: Any) -> None:
                # No name lookups here: this runs on the main thread for every request a page
                # makes, so a page naming many slow hosts would stall the run. Addresses written
                # out as literals are refused on the spot; names are vetted by the guard proxy.
                request = route.request
                if request.resource_type in ("image", "media", "font") or self._literal_refused(request.url):
                    route.abort()
                else:
                    route.continue_()

            statuses: list[int] = []

            def note_status(reply: Any) -> None:
                try:
                    if reply.request.is_navigation_request() and reply.frame == page.main_frame:
                        statuses.append(reply.status)
                except Exception:  # the frame went away mid-event
                    pass

            context.route("**/*", guard)  # the whole context: embedded frames and popups too
            page = context.new_page()
            page.on("response", note_status)
            response = page.goto(url, wait_until="domcontentloaded", timeout=left(timeout_ms))
            try:
                page.wait_for_load_state("networkidle", timeout=left(step_ms))
            except FetchError:
                raise
            except Exception:
                log.debug("%s never went network-idle; reading it as is", url)
            if options.wait_for and _frame_with(page, options.wait_for, left(step_ms)) is None:
                raise FetchError(f"{url}: selector {options.wait_for!r} never appeared")
            if options.scroll:
                for _ in range(6):
                    page.locator("html").evaluate("() => window.scrollBy(0, 4000)", timeout=left(5000))
                    page.wait_for_timeout(250)
            for selector in options.click:
                for _ in range(options.click_repeat):
                    frame = _frame_with(page, selector, left(300))
                    if frame is None:
                        break
                    button = frame.locator(selector).first
                    try:
                        button.wait_for(state="visible", timeout=left(1000))
                        button.click(timeout=left(5000))
                    except FetchError:
                        raise
                    except Exception:
                        break
                    page.wait_for_timeout(1200)
            if options.wait_ms:
                page.wait_for_timeout(left(options.wait_ms))
            # The route guard sees a request before its redirects are followed, so the place the
            # page finally landed is checked again before anything is read from it.
            final_url = page.url
            if not final_url.startswith(("http://", "https://")):
                # chrome-error:// and the like: the page navigated itself somewhere that failed or was refused.
                refused = self._proxy.refused[refused_before:] if self._proxy else []
                why = f"it led to {refused[-1]}, which is not a public internet address" if refused else f"it ended on {final_url}"
                raise FetchError(f"{url}: browser load failed: {why}")
            self.check_url(final_url)
            if use_robots and final_url.split("#")[0] != url.split("#")[0]:
                left(1)  # raises if the page's time is already used up
                self.check_robots(final_url, deadline)  # the page redirected: the place it led to has rules of its own
            html = _with_frames(page, self.is_allowed, left(step_ms), self.max_bytes, left)
            # The status of the document that is being read, not of the first one loaded.
            status = statuses[-1] if statuses else response.status if response is not None else 200
        except FetchError:
            raise
        except Exception as exc:
            reason = str(exc).splitlines()[0]
            refused = self._proxy.refused[refused_before:] if self._proxy else []
            if refused and "ERR_TUNNEL_CONNECTION_FAILED" in reason:
                reason = f"it led to {refused[0]}, which is not a public internet address"
            elif "Timeout" in type(exc).__name__:
                reason = f"timed out ({reason})"
            raise FetchError(f"{url}: browser load failed: {reason}") from exc
        finally:
            self._last_request[host] = time.monotonic()
            try:
                context.close()
            except Exception:
                log.debug("ignoring error while closing the browser context", exc_info=True)
        if status >= 400:
            refused = self._proxy.refused[refused_before:] if self._proxy else []
            if status == 403 and (urlsplit(final_url).hostname or "") in refused:
                raise FetchError(f"{url}: it led to {final_url}, which is not a public internet address")
            raise FetchError(f"{url}: HTTP {status}", status=status)
        return Page(url=final_url, status=status, content_type="text/html; charset=utf-8", body=html.encode("utf-8"), rendered=True)

    def fetch(
        self,
        url: str,
        mode: str = "http",
        options: BrowserOptions | None = None,
        *,
        robots: bool | None = None,
        timezone: str | None = None,
    ) -> Page:
        return self.render(url, options, robots=robots, timezone=timezone) if mode == "browser" else self.get(url, robots=robots)

    # -- lifecycle -------------------------------------------------------
    def _stop_browser(self) -> None:
        for closer in (getattr(self._browser, "close", None), getattr(self._playwright, "stop", None)):
            if closer is not None:
                try:
                    closer()
                except Exception:
                    log.debug("ignoring error while shutting the browser down", exc_info=True)
        self._browser = None
        self._playwright = None
        if self._proxy is not None:
            self._proxy.stop()
            self._proxy = None

    def close(self) -> None:
        self._stop_browser()
        self._client.close()

    def __enter__(self) -> "Fetcher":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
