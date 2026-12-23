import httpx
import pytest

from show_aggregator.fetch import Fetcher, FetchError, Page, host_is_public, is_public_address, same_site, text_codec


def test_get_returns_the_page(site):
    site.add("https://club.example/shows", "<p>hello</p>")
    with site.fetcher() as fetcher:
        page = fetcher.get("https://club.example/shows")
    assert page.status == 200 and page.text == "<p>hello</p>" and page.media_type == "text/html"


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.5", "192.168.1.1", "169.254.169.254", "::1", "fd00::1", "0.0.0.0"])
def test_private_and_loopback_addresses_are_refused(site, address):
    with site.fetcher(resolver=lambda host: [address]) as fetcher:
        with pytest.raises(FetchError, match="not a public"):
            fetcher.get("https://internal.example/")
    assert site.requests == []


def test_a_host_with_any_private_address_is_refused():
    assert host_is_public("x.example", lambda host: ["93.184.216.34"])
    assert not host_is_public("x.example", lambda host: ["93.184.216.34", "10.0.0.1"])
    assert not host_is_public("x.example", lambda host: [])


def test_non_http_urls_are_refused(site):
    with site.fetcher() as fetcher:
        for url in ("file:///etc/passwd", "ftp://x.example/a", "javascript:alert(1)"):
            with pytest.raises(FetchError):
                fetcher.get(url)


def test_redirects_are_followed_and_each_hop_is_checked(site):
    site.add("https://club.example/a", status=302, headers={"location": "/b"})
    site.add("https://club.example/b", status=301, headers={"location": "http://metadata.internal/secret"})
    resolver = lambda host: ["10.1.1.1"] if host == "metadata.internal" else ["93.184.216.34"]  # noqa: E731
    with site.fetcher(resolver=resolver) as fetcher:
        with pytest.raises(FetchError, match="not a public"):
            fetcher.get("https://club.example/a")
    assert "http://metadata.internal/secret" not in site.urls()


def test_redirect_loops_stop(site):
    site.add("https://club.example/a", status=302, headers={"location": "/a"})
    with site.fetcher() as fetcher:
        with pytest.raises(FetchError, match="redirects"):
            fetcher.get("https://club.example/a")


def test_transient_errors_are_retried_then_reported(site):
    calls = {"n": 0}

    def flaky(request):
        calls["n"] += 1
        return httpx.Response(504 if calls["n"] < 3 else 200, content=b"ok")

    site.handle("https://club.example/flaky", flaky)
    site.add("https://club.example/down", status=503)
    with site.fetcher() as fetcher:
        assert fetcher.get("https://club.example/flaky").body == b"ok"
        with pytest.raises(FetchError, match="HTTP 503"):
            fetcher.get("https://club.example/down")
    assert calls["n"] == 3


def test_client_errors_are_not_retried(site):
    site.add("https://club.example/gone", status=404)
    with site.fetcher() as fetcher:
        with pytest.raises(FetchError, match="HTTP 404"):
            fetcher.get("https://club.example/gone")
    assert site.urls().count("https://club.example/gone") == 1


def test_oversized_responses_are_refused(site):
    site.add("https://club.example/big", b"x" * 5000)
    with site.fetcher(max_bytes=1000) as fetcher:
        with pytest.raises(FetchError, match="larger than"):
            fetcher.get("https://club.example/big")


def test_robots_txt_is_honoured_and_fetched_once(site):
    site.add("https://club.example/robots.txt", "User-agent: *\nDisallow: /*?format=json\n", content_type="text/plain")
    site.add("https://club.example/events", "<p>ok</p>")
    with site.fetcher() as fetcher:
        assert fetcher.get("https://club.example/events").status == 200
        with pytest.raises(FetchError, match="robots.txt"):
            fetcher.get("https://club.example/events?format=json")
        # A published feed is a subscription, not a crawl: callers may skip the check.
        assert fetcher.get("https://club.example/events?format=json", robots=False).status == 200
    assert site.urls().count("https://club.example/robots.txt") == 1


@pytest.mark.parametrize("status, allowed", [(404, True), (403, True), (500, False)])
def test_robots_txt_error_statuses(site, status, allowed):
    site.add("https://club.example/robots.txt", status=status, content_type="text/plain")
    site.add("https://club.example/events", "<p>ok</p>")
    with site.fetcher(retries=0) as fetcher:
        if allowed:
            assert fetcher.get("https://club.example/events").status == 200
        else:
            with pytest.raises(FetchError, match="robots.txt"):
                fetcher.get("https://club.example/events")


def test_robots_can_be_switched_off(site):
    site.add("https://club.example/robots.txt", "User-agent: *\nDisallow: /\n", content_type="text/plain")
    site.add("https://club.example/events", "<p>ok</p>")
    with site.fetcher(respect_robots=False) as fetcher:
        assert fetcher.get("https://club.example/events").status == 200


def test_same_site():
    assert same_site("https://www.club.example/a", "https://club.example/b")
    assert not same_site("https://club.example.evil.test/a", "https://club.example/b")
    assert not same_site("https://other.example/a", "https://club.example/b")


def test_markup_respects_a_declared_charset():
    page = Page(url="https://x.example/", status=200, content_type="text/html; charset=ISO-8859-1", body="café".encode("latin-1"))
    assert page.markup == "café"
    undeclared = Page(url="https://x.example/", status=200, content_type="text/html", body=b"<p>x</p>")
    assert undeclared.markup == b"<p>x</p>"


def test_a_response_compressed_several_times_over_is_refused(site):
    site.add("https://club.example/bomb", b"\x1f\x8b", headers={"content-encoding": "gzip, gzip"})
    site.add("https://club.example/fine", b"plain", headers={"content-encoding": "identity"})
    with site.fetcher(retries=0) as fetcher:
        with pytest.raises(FetchError, match="compressed 2 times"):
            fetcher.get("https://club.example/bomb")
        assert fetcher.get("https://club.example/fine").body == b"plain"


def test_a_response_that_never_finishes_is_abandoned(site, monkeypatch):
    import httpx

    def drip():
        while True:
            yield b"x" * 10

    site.handle("https://club.example/slow", lambda request: httpx.Response(200, content=drip()))
    clock = iter(range(0, 10_000_000, 2))
    with site.fetcher(retries=0, timeout=5) as fetcher:
        monkeypatch.setattr("show_aggregator.fetch.time.monotonic", lambda: next(clock))
        with pytest.raises(FetchError, match="took longer than 20s"):
            fetcher.get("https://club.example/slow", robots=False)


def test_a_venue_can_ask_for_robots_even_when_the_default_is_off(site):
    site.add("https://club.example/robots.txt", "User-agent: *\nDisallow: /\n", content_type="text/plain")
    site.add("https://club.example/events", "<p>ok</p>")
    with site.fetcher(respect_robots=False) as fetcher:
        assert fetcher.get("https://club.example/events").status == 200
        with pytest.raises(FetchError, match="robots.txt"):
            fetcher.get("https://club.example/events", robots=True)


def test_addresses_are_vetted_at_connection_time():
    answers = {"good.example": ["93.184.216.34"], "mixed.example": ["93.184.216.34", "10.0.0.5"], "none.example": []}
    with Fetcher(user_agent="test", connect_resolver=lambda host: answers[host]) as fetcher:
        assert fetcher.vet("good.example") == ["93.184.216.34"] and fetcher.vet("8.8.8.8") == ["8.8.8.8"]
        for host in ("mixed.example", "127.0.0.1", "[::1]", "169.254.169.254", "none.example"):
            with pytest.raises(FetchError):
                fetcher.vet(host)
    with Fetcher(user_agent="test", allow_private=True, connect_resolver=lambda host: answers[host]) as fetcher:
        assert sorted(fetcher.vet("mixed.example")) == sorted(answers["mixed.example"]) and fetcher.vet("127.0.0.1") == ["127.0.0.1"]
    # IPv4 addresses are tried first, so a host without an IPv6 route does not wait on each IPv6 address.
    with Fetcher(user_agent="test", connect_resolver=lambda host: ["2606:2800:220:1::1", "93.184.216.34"]) as fetcher:
        assert fetcher.vet("dual.example") == ["93.184.216.34", "2606:2800:220:1::1"]


def test_robots_txt_with_a_byte_order_mark_is_read_whatever_charset_the_server_declares(site):
    # The file is UTF-8 by definition. Decoded as the declared Latin-1, the mark would turn into
    # three stray characters in front of "User-agent" and the whole first group would be ignored.
    body = "\ufeffUser-agent: *\nDisallow: /private\n".encode("utf-8")
    site.add("https://club.example/robots.txt", body, content_type="text/plain; charset=ISO-8859-1")
    site.add("https://club.example/private/list", "<p>x</p>")
    with site.fetcher() as fetcher:
        with pytest.raises(FetchError, match="robots.txt"):
            fetcher.get("https://club.example/private/list")


# -- third review round -----------------------------------------------------------


def test_only_real_page_encodings_are_taken_from_the_charset_header():
    import time

    assert [text_codec(name) for name in ("UTF8", "latin-1", "windows-1252", "Shift_JIS", "euc-kr", "gb18030")] == ["utf-8", "iso8859-1", "cp1252", "shift_jis", "euc_kr", "gb18030"]
    # Python also knows "codecs" that are no page encoding; punycode takes quadratic time on a long body.
    assert {text_codec(name) for name in ("punycode", "idna", "undefined", "unicode_escape", "utf-7", "rot13", "base64", "nonsense", "")} == {"utf-8"}
    page = Page(url="https://club.example/", status=200, content_type="text/html; charset=punycode", body=b"-" + b"9" * 400_000)
    started = time.monotonic()
    assert page.text.startswith("-999") and page.markup is page.text  # decoded once, as UTF-8
    assert time.monotonic() - started < 1
    assert Page(url="https://club.example/", status=200, content_type="text/html; charset=idna", body=b"xn--caf-dma.example").text == "xn--caf-dma.example"


def test_a_host_name_that_cannot_exist_is_refused_without_a_lookup(site):
    import time

    asked = []

    def resolver(host):
        asked.append(host)
        return ["93.184.216.34"]

    label = "".join(chr(0x4E00 + i) for i in range(20_000))  # one over-long international label
    with site.fetcher(resolver=resolver) as fetcher:
        started = time.monotonic()
        assert not fetcher.is_allowed(f"https://{label}.club.example/event/1")
        assert not fetcher.is_allowed("https://" + "a" * 64 + ".club.example/")
        assert not fetcher.is_allowed("https://" + ".".join(["abcdefgh"] * 40) + "/")  # over 253 characters in all
        assert time.monotonic() - started < 1 and asked == []
        with pytest.raises(FetchError, match="not a possible host name"):
            fetcher.vet(f"{label}.club.example")
        assert fetcher.is_allowed("https://" + "a" * 63 + ".club.example/") and len(asked) == 1


def test_a_host_is_looked_up_once_a_run_even_when_the_lookup_fails(site):
    asked = []

    def resolver(host):
        asked.append(host)
        if host == "dead.example":
            raise OSError("no answer from the name server")
        return ["93.184.216.34"]

    with site.fetcher(resolver=resolver) as fetcher:
        for n in range(50):
            assert not fetcher.is_allowed(f"https://dead.example/poster-{n}.jpg")
            assert fetcher.is_allowed(f"https://cdn.example/poster-{n}.jpg")
    assert sorted(asked) == ["cdn.example", "dead.example"]


@pytest.mark.parametrize(
    "address, public",
    [
        ("8.8.8.8", True),
        ("2001:4860:4860::8888", True),
        ("64:ff9b::808:808", True),  # NAT64 form of 8.8.8.8
        ("fec0::1", False),  # old IPv6 site-local range, which Linux still routes
        ("64:ff9b::7f00:1", False),  # NAT64 form of 127.0.0.1
        ("64:ff9b::c0a8:101", False),  # NAT64 form of 192.168.1.1
        ("2002:7f00:1::1", False),  # 6to4 form of 127.0.0.1
        ("::127.0.0.1", False),
        ("::ffff:10.0.0.1", False),
        ("224.0.0.1", False),
        ("ff02::1", False),
        ("fe80::1%eth0", False),
    ],
)
def test_which_addresses_count_as_the_public_internet(address, public):
    assert is_public_address(address) is public
    with Fetcher(user_agent="show-aggregator/0.1 (test)") as fetcher:
        if public:
            assert fetcher.vet(address.split("%")[0]) == [address.split("%")[0]]
        else:
            with pytest.raises(FetchError):
                fetcher.vet(address.split("%")[0])


def test_redirects_and_retries_share_one_allowance_of_time(site, monkeypatch):
    # Every exchange stays just inside its own budget; together they may not take more than two.
    clock = [0.0]

    def slow_redirect(request):
        clock[0] += 18  # of a 20 s budget
        return httpx.Response(302, headers={"location": "/slow"})

    def slow_error(request):
        clock[0] += 18
        return httpx.Response(503)

    site.handle("https://club.example/slow", slow_redirect)
    site.handle("https://club.example/down", slow_error)
    with site.fetcher(retries=3, timeout=5) as fetcher:
        monkeypatch.setattr("show_aggregator.fetch.time.monotonic", lambda: clock[0])
        with pytest.raises(FetchError, match="used up the time allowed"):
            fetcher.get("https://club.example/slow", robots=False)
        assert len(site.requests) == 3 and clock[0] <= 60
        site.requests.clear()
        with pytest.raises(FetchError, match="HTTP 503|used up the time allowed"):
            fetcher.get("https://club.example/down", robots=False)
        assert len(site.requests) <= 3


def test_the_place_a_redirect_leads_to_is_checked_against_robots_txt(site):
    site.add("https://club.example/robots.txt", "User-agent: *\nDisallow: /private/\n", content_type="text/plain")
    site.add("https://tickets.example/robots.txt", "User-agent: *\nDisallow: /\n", content_type="text/plain")
    site.add("https://club.example/events", status=302, headers={"location": "/private/list"})
    site.add("https://club.example/private/list", "<p>PRIVATE LIST</p>")
    site.add("https://club.example/shows", status=302, headers={"location": "https://tickets.example/club"})
    site.add("https://tickets.example/club", "<p>tickets</p>")
    site.add("https://club.example/old", status=302, headers={"location": "/new"})
    site.add("https://club.example/new", "<p>moved</p>")
    with site.fetcher() as fetcher:
        with pytest.raises(FetchError, match="private/list: disallowed by the site's robots.txt"):
            fetcher.get("https://club.example/events")
        with pytest.raises(FetchError, match="tickets.example/club: disallowed by the site's robots.txt"):
            fetcher.get("https://club.example/shows")
        assert "https://tickets.example/club" not in site.urls()
        assert fetcher.get("https://club.example/old").body == b"<p>moved</p>"
        assert fetcher.get("https://club.example/shows", robots=False).body == b"<p>tickets</p>"  # a feed asked for by name


def test_a_long_or_mislabelled_robots_txt_still_counts(site):
    rules = "User-agent: *\nDisallow: /\n"
    site.add("https://long.example/robots.txt", rules + "# padding\n" * 70_000, content_type="text/plain")  # about 630 KiB
    site.add("https://php.example/robots.txt", rules, content_type="text/html; charset=UTF-8")  # a generated file with PHP's default type
    site.add("https://soft404.example/robots.txt", "<!DOCTYPE html>\n<html><body>Disallow: / is not what this page says</body></html>")
    for host in ("long", "php", "soft404"):
        site.add(f"https://{host}.example/events", "<p>EVENTS</p>")
    with site.fetcher() as fetcher:
        for host in ("long", "php"):
            with pytest.raises(FetchError, match="robots.txt"):
                fetcher.get(f"https://{host}.example/events")
        assert fetcher.get("https://soft404.example/events").status == 200


def test_reading_the_rules_of_a_redirect_target_comes_out_of_the_same_allowance(site, monkeypatch):
    clock = [0.0]

    def slow_rules(request):
        clock[0] += 50  # far more than the 40 s one call may take in all
        return httpx.Response(200, content=b"User-agent: *\nDisallow:\n", headers={"content-type": "text/plain"})

    site.add("https://club.example/robots.txt", "User-agent: *\nDisallow:\n", content_type="text/plain")
    site.add("https://club.example/events", status=302, headers={"location": "https://tickets.example/club"})
    site.handle("https://tickets.example/robots.txt", slow_rules)
    site.add("https://tickets.example/club", "<p>tickets</p>")
    with site.fetcher(retries=0, timeout=5) as fetcher:
        monkeypatch.setattr("show_aggregator.fetch.time.monotonic", lambda: clock[0])
        with pytest.raises(FetchError, match="used up the time allowed"):
            fetcher.get("https://club.example/events")
        assert "https://tickets.example/club" not in site.urls()
        # Had the rules been unreadable, nothing would have been remembered about them: the site is asked again.
        site.handle("https://tickets.example/robots.txt", lambda request: (_ for _ in ()).throw(httpx.ReadTimeout("slow", request=request)))
        fetcher._robots.pop("https://tickets.example", None)
        clock[0] = 1000.0
        monkeypatch.setattr("show_aggregator.fetch.time.monotonic", lambda: clock.__setitem__(0, clock[0] + 30) or clock[0])
        with pytest.raises(FetchError, match="took the rest of the time allowed|used up the time allowed"):
            fetcher.get("https://club.example/events")
        assert "https://tickets.example" not in fetcher._robots
