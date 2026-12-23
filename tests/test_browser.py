"""The headless-browser path. The real-Chromium test runs only where Chromium is installed
(the Docker image); the frame helpers are tested everywhere with stand-ins."""

import http.server
import threading
import time
from urllib.parse import urlsplit

import pytest

from show_aggregator.fetch import Fetcher, FetchError, _frame_with, _with_frames
from show_aggregator.spec import BrowserOptions


class FakeLocator:
    """Stands in for a Playwright locator: every call takes a timeout, as the real ones are required to."""

    def __init__(self, found, value=""):
        self.found, self.value = found, value
        self.first = self

    def wait_for(self, *, state, timeout):
        if not self.found:
            raise TimeoutError(f"not {state} within {timeout} ms")

    def evaluate(self, script, limit=None, *, timeout):
        # The two scripts the crawler runs: the whole document (its length instead, when over the
        # limit) and a frame's content cut to the limit.
        if limit is not None and "outerHTML" in script and len(self.value) > limit:
            return len(self.value)
        return self.value[:limit] if limit is not None and "innerHTML" in script else self.value


class FakeFrame:
    def __init__(self, url, body, selectors=(), broken=False):
        self.url, self.body, self.selectors, self.broken = url, body, selectors, broken

    def locator(self, selector):
        if self.broken:
            raise RuntimeError("frame was detached")
        return FakeLocator(selector in self.selectors or selector == "body", self.body)


class FakePage:
    def __init__(self, html, frames):
        self.html, self.frames = html, [FakeFrame("https://x.example/", "", ("#main",)), *frames]

    def locator(self, selector):
        return FakeLocator(True, self.html)


def test_embedded_frames_are_appended_to_the_page():
    page = FakePage("<html><body><p>Outer</p></body></html>", [FakeFrame('https://widget.example/"x', "<div>Frame Show</div>"), FakeFrame("about:blank", "  "), FakeFrame("https://gone.example/", "x", broken=True)])
    html = _with_frames(page)
    assert html == '<html><body><p>Outer</p><div data-embedded-frame="https://widget.example/&quot;x"><div>Frame Show</div></div></body></html>'
    assert _with_frames(FakePage("<p>no frames</p>", [])) == "<p>no frames</p>"


def test_a_rendered_page_over_the_size_limit_is_refused_before_it_is_handed_over():
    big = "<html><body>" + "<p>row</p>" * 1000 + "</body></html>"
    with pytest.raises(FetchError, match="rendered page larger than 5000 characters"):
        _with_frames(FakePage(big, []), max_chars=5000)
    assert _with_frames(FakePage(big, []), max_chars=len(big)) == big


def test_reading_the_frames_stays_inside_the_pages_time():
    asked = []

    class TimedFrame(FakeFrame):
        def locator(self, selector):
            outer = self

            class Body:
                def evaluate(self, script, limit, *, timeout):
                    asked.append(timeout)
                    return outer.body

            return Body()

    def clock(*remaining):
        left_ms = iter(remaining)

        def left(cap_ms):
            try:
                return min(cap_ms, next(left_ms))
            except StopIteration:
                raise FetchError("the page took longer than 15s to load and read")

        return left

    frames = [TimedFrame(f"https://widget.example/{n}", f"<p>Frame {n}</p>") for n in range(3)]
    page = FakePage("<html><body><p>Outer</p></body></html>", frames)
    html = _with_frames(page, timeout_ms=3000, left=clock(9000, 4000, 700))
    assert asked == [3000, 3000, 700]  # each frame gets what is left, and never more than one step's worth
    assert all(f"Frame {n}" in html for n in range(3))
    # Out of time with a frame still unread: no page at all, rather than one that passes for the whole listing.
    checked = []
    with pytest.raises(FetchError, match="took longer"):
        _with_frames(page, lambda url: checked.append(url) or True, left=clock(4000))
    assert checked == ["https://widget.example/0"]  # and no address is looked up once the time is gone


def test_a_frame_that_landed_on_a_refused_address_is_left_out():
    page = FakePage("<html><body><p>Outer</p></body></html>", [FakeFrame("http://192.168.1.1/admin", "<p>router settings</p>"), FakeFrame("https://widget.example/", "<p>Frame Show</p>")])
    html = _with_frames(page, lambda url: "192.168" not in url)
    assert "router settings" not in html and "Frame Show" in html


def test_selectors_are_looked_up_in_every_frame():
    widget = FakeFrame("https://widget.example/", "", (".more",))
    page = FakePage("", [FakeFrame("https://gone.example/", "", broken=True), widget])
    assert _frame_with(page, ".more", 0) is widget
    assert _frame_with(page, "#main", 0) is page.frames[0]
    assert _frame_with(page, ".absent", 0) is None


class SlowFrame:
    """A frame in which nothing is ever found, and every look takes as long as it is allowed."""

    url = "https://ads.example/"

    def __init__(self):
        self.waits = []

    def locator(self, selector):
        frame = self

        class Never:
            first = None

            def wait_for(self, *, state, timeout):
                frame.waits.append(timeout)
                time.sleep(timeout / 1000)
                raise TimeoutError("not attached")

        never = Never()
        never.first = never
        return never


def test_a_page_stuffed_with_frames_cannot_stretch_a_selector_wait():
    frames = [SlowFrame() for _ in range(200)]
    page = FakePage("", frames)
    page.frames = frames  # no frame has the selector, not even the main one
    started = time.monotonic()
    assert _frame_with(page, ".never", 400) is None
    assert time.monotonic() - started < 1.5  # 200 frames at 300 ms each would be a minute
    assert not any(frame.waits for frame in frames[13:])  # only the frames whose content is read are searched
    started = time.monotonic()
    assert _frame_with(page, ".never", 0) is None  # a zero wait still looks once, briefly, and returns
    assert time.monotonic() - started < 1.5


class ScriptedRoute:
    def __init__(self, url, kind, log):
        self.request = type("Request", (), {"url": url, "resource_type": kind})()
        self._log = log

    def abort(self):
        self._log.append(("abort", self.request.url))

    def continue_(self):
        self._log.append(("continue", self.request.url))


class ScriptedPage(FakePage):
    """A page that makes the given requests while loading and ends up at ``lands_on``."""

    def __init__(self, context, requests, lands_on):
        super().__init__("<html><body><p>Scripted Show Jan 9</p></body></html>", [])
        self.context, self.requests, self.lands_on = context, requests, lands_on
        self.url = "about:blank"
        self.main_frame = self.frames[0]

    def on(self, event, handler):
        pass

    def goto(self, url, **kwargs):
        for request_url, kind in self.requests:
            self.context.guard(ScriptedRoute(request_url, kind, self.context.log))
        self.url = self.lands_on or url
        return type("Response", (), {"status": 200})()

    def wait_for_load_state(self, state, **kwargs):
        pass

    def wait_for_timeout(self, ms):
        pass


class ScriptedBrowser:
    def __init__(self, requests=(), lands_on=None):
        self.requests, self.lands_on, self.log, self.guard = list(requests), lands_on, [], None

    def new_context(self, **kwargs):
        return self

    def route(self, pattern, handler):
        self.guard = handler

    def new_page(self):
        return ScriptedPage(self, self.requests, self.lands_on)

    def close(self):
        pass


def scripted_fetcher(browser, resolved):
    def resolver(host):
        resolved.append(host)
        return ["93.184.216.34"]

    fetcher = Fetcher(user_agent="test", delay=0, respect_robots=False, resolver=resolver)
    fetcher._browser = browser  # stands in for Chromium; nothing is launched
    return fetcher


def test_the_request_guard_looks_up_no_names():
    names = [(f"https://tracker{i}.example/pixel.js", "script") for i in range(40)]
    literals = [("http://192.168.1.1/admin", "fetch"), ("http://[::1]:8080/x", "xhr"), ("http://127.0.0.1:9/", "document")]
    browser = ScriptedBrowser([*names, *literals, ("https://img.example/poster.png", "image"), ("data:text/plain,hi", "other")])
    resolved: list[str] = []
    fetcher = scripted_fetcher(browser, resolved)
    try:
        page = fetcher.render("https://club.example/shows")
    finally:
        fetcher._browser = None
    assert "Scripted Show Jan 9" in page.text
    # A page naming many hosts costs no lookups on the crawler's own thread: names go to the guard proxy to vet.
    assert set(resolved) == {"club.example"}
    aborted = [url for action, url in browser.log if action == "abort"]
    assert aborted == [*(url for url, _ in literals), "https://img.example/poster.png"]
    assert [url for action, url in browser.log if action == "continue"] == [*(url for url, _ in names), "data:text/plain,hi"]


def test_a_page_that_ends_on_a_browser_error_page_is_a_failure_not_an_empty_listing():
    resolved: list[str] = []
    fetcher = scripted_fetcher(ScriptedBrowser(lands_on="chrome-error://chromewebdata/"), resolved)
    try:
        with pytest.raises(FetchError, match="browser load failed: it ended on chrome-error://"):
            fetcher.render("https://club.example/shows")
    finally:
        fetcher._browser = None


def test_the_browser_path_refuses_private_addresses_before_launching_anything():
    with Fetcher(user_agent="test", delay=0, resolver=lambda host: ["127.0.0.1"]) as fetcher:
        with pytest.raises(FetchError, match="not a public"):
            fetcher.render("http://localhost:8000/")
        assert fetcher._browser is None


PAGE = b"""<html><body>
<div id="list"></div>
<button id="more">Load more</button>
<iframe srcdoc="<div class='widget'>Frame Show Jan 12</div><button class='fmore'>More</button><script>document.querySelector('.fmore').onclick=function(){document.body.insertAdjacentHTML('beforeend','<p>Frame Extra Jan 13</p>');this.remove()}</script>"></iframe>
<img src="/pixel.png">
<script>
setTimeout(function () { document.getElementById('list').innerHTML = '<p class="show">JS Show Jan 9</p>'; }, 300);
var n = 0;
document.getElementById('more').onclick = function () {
  n++; document.getElementById('list').insertAdjacentHTML('beforeend', '<p class="show">Loaded ' + n + '</p>');
  if (n >= 2) { this.remove(); }
};
document.body.insertAdjacentHTML('beforeend', '<p>Zone: ' + Intl.DateTimeFormat().resolvedOptions().timeZone + '</p>');
</script></body></html>"""


HANG = b"<html><body><p>Stuck</p><script>setTimeout(function () { for (;;) {} }, 300);</script></body></html>"


@pytest.fixture
def local_site():
    seen: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.path)
            body = PAGE if self.path == "/" else HANG if self.path == "/hang" else b"x"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8" if self.path in ("/", "/hang") else "image/png")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}/", seen
    server.shutdown()


def test_real_chromium_renders_scripts_frames_and_clicks(local_site):
    url, seen = local_site
    fetcher = Fetcher(user_agent="test", delay=0, allow_private=True, respect_robots=False, browser_timezone="America/New_York")
    try:
        try:
            fetcher._ensure_browser()
        except FetchError as exc:
            pytest.skip(f"Chromium is not available here: {exc}")
        options = BrowserOptions(wait_for=".show", click=["#more", ".fmore"], click_repeat=4)
        page = fetcher.render(url, options)
        with pytest.raises(FetchError, match="never appeared"):
            fetcher.render(url, BrowserOptions(wait_for=".does-not-exist"))
    finally:
        fetcher.close()
    text = page.text
    assert page.rendered and "JS Show Jan 9" in text  # script-built content
    assert "Loaded 1" in text and "Loaded 2" in text and "Loaded 3" not in text  # clicked until the button went away
    assert "Frame Show Jan 12" in text and "Frame Extra Jan 13" in text  # iframe content, and a click inside it
    assert "Zone: America/New_York" in text  # pages that format dates in the browser see the venue's zone
    assert "/pixel.png" not in seen  # images are never downloaded


def test_real_chromium_gives_up_on_a_page_whose_script_never_yields(local_site):
    url, _ = local_site
    fetcher = Fetcher(user_agent="test", delay=0, timeout=4, allow_private=True, respect_robots=False)
    try:
        try:
            fetcher._ensure_browser()
        except FetchError as exc:
            pytest.skip(f"Chromium is not available here: {exc}")
        started = time.monotonic()
        with pytest.raises(FetchError):
            fetcher.render(url + "hang")
        assert time.monotonic() - started < 30
        # The stuck page was thrown away with its context; the browser itself is still usable.
        assert "JS Show Jan 9" in fetcher.render(url, BrowserOptions(wait_for=".show")).text
    finally:
        fetcher.close()


class OnlyLocalhost(Fetcher):
    """Treats the name ``localhost`` as the one public host, so these tests need no internet."""

    def check_url(self, url):
        if urlsplit(url).hostname != "localhost":
            raise FetchError(f"refusing {url!r}: host is not a public internet address")

    def vet(self, host):
        if host != "localhost":
            raise FetchError(f"refusing to connect to {host}: it is not a public internet address")
        return ["127.0.0.1"]


@pytest.fixture
def outside_and_inside():
    """Two local servers: one plays a venue's public site, the other a service on the private network."""
    inside_hits: list[str] = []

    def serve(handler):
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    class Quiet(http.server.BaseHTTPRequestHandler):
        def reply(self, body, status=200, location=None):
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            if location:
                self.send_header("Location", location)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    class Inside(Quiet):
        def do_GET(self):
            inside_hits.append(self.path)
            self.reply(b"<html><body><p>TOP SECRET router settings</p></body></html>")

    inside = serve(Inside)
    secret = f"http://127.0.0.1:{inside.server_address[1]}/secret"

    class Outside(Quiet):
        def do_GET(self):
            if self.path in ("/redirect", "/hop"):
                self.reply(b"", 302, secret)
            elif self.path == "/frames":
                self.reply(b"<html><body><p>Outer Show Jan 9</p><iframe src='/hop'></iframe></body></html>")
            elif self.path == "/leaves":
                page = f"<html><body><p>Leaving Show Jan 9</p><script>setTimeout(function () {{ location.href = '{secret}'; }}, 100);</script></body></html>"
                self.reply(page.encode())
            elif self.path == "/script":
                page = f"<html><body><p>Scripted Show Jan 9</p><script>fetch('{secret}').catch(function () {{}}); new Image().src = '{secret}';</script></body></html>"
                self.reply(page.encode())
            else:
                self.reply(b"<html><body><p>Plain Show Jan 9</p></body></html>")

    outside = serve(Outside)
    yield f"http://localhost:{outside.server_address[1]}", inside_hits
    for server in (outside, inside):
        server.shutdown()
        server.server_close()


def test_real_chromium_cannot_be_led_to_a_private_address(outside_and_inside):
    outside, inside_hits = outside_and_inside
    fetcher = OnlyLocalhost(user_agent="test", delay=0, timeout=10, respect_robots=False)
    try:
        try:
            fetcher._ensure_browser()
        except FetchError as exc:
            pytest.skip(f"Chromium is not available here: {exc}")
        assert "Plain Show Jan 9" in fetcher.render(outside + "/").text  # ordinary pages pass through the guard proxy
        with pytest.raises(FetchError, match="not a public internet address"):
            fetcher.render(outside + "/redirect")  # the page itself redirects inward
        framed = fetcher.render(outside + "/frames").text  # a frame on the page redirects inward
        assert "Outer Show Jan 9" in framed and "TOP SECRET" not in framed
        scripted = fetcher.render(outside + "/script").text  # the page's script asks for an inside address
        assert "Scripted Show Jan 9" in scripted and "TOP SECRET" not in scripted
        # A page that sends itself inward once loaded ends on the browser's error page. That is
        # reported as a failed load; it must not pass for a page with no shows on it.
        with pytest.raises(FetchError, match="browser load failed"):
            fetcher.render(outside + "/leaves", BrowserOptions(wait_ms=1500))
    finally:
        fetcher.close()
    assert inside_hits == []  # nothing ever reached the private service, not even a blind request
