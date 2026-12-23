"""Connections are made only to vetted addresses, for plain requests and for the browser's proxy.

These tests use real sockets on the loopback interface and never leave the machine.
"""

import http.server
import socket
import threading
import time

import httpx
import pytest

from show_aggregator.fetch import Fetcher, FetchError
from show_aggregator.netguard import GuardProxy, pinned_transport


@pytest.fixture
def local_http():
    hits: list[tuple] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append((self.path, self.headers.get("Host"), self.headers.get("Proxy-Connection")))
            body = b"hello from the local server"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1], hits
    server.shutdown()
    server.server_close()


def refuse(host):
    raise FetchError(f"refusing to connect to {host}")


def through(proxy: GuardProxy, payload: str, then: bytes | None = None) -> bytes:
    """Send ``payload`` to the proxy (and ``then`` after its first answer); return everything it sends back."""
    port = int(proxy.url.rsplit(":", 1)[1])
    received = b""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(payload.encode())
        if then is not None:
            received += sock.recv(4096)
            sock.sendall(then)
        while True:
            data = sock.recv(65536)
            if not data:
                break
            received += data
    return received


@pytest.fixture
def proxy_for():
    started: list[GuardProxy] = []

    def make(vet):
        proxy = GuardProxy(vet, idle_timeout=5)
        proxy.start()
        started.append(proxy)
        return proxy

    yield make
    for proxy in started:
        proxy.stop()


def test_a_request_connects_to_the_vetted_address_not_to_the_name(local_http):
    port, hits = local_http
    # "venue.test" exists in no DNS: the request can only succeed by connecting to the address vetting returned.
    with httpx.Client(transport=pinned_transport(lambda host: ["127.0.0.1"])) as client:
        response = client.get(f"http://venue.test:{port}/shows")
    assert response.text == "hello from the local server" and hits == [("/shows", f"venue.test:{port}", None)]


def test_a_name_that_changes_its_answer_between_check_and_connection_is_refused(local_http):
    port, hits = local_http
    # The check before the request sees a public address; by connection time the name points at this machine.
    with Fetcher(user_agent="test", delay=0, retries=0, resolver=lambda host: ["93.184.216.34"], connect_resolver=lambda host: ["127.0.0.1"]) as fetcher:
        with pytest.raises(FetchError, match="not a public internet address"):
            fetcher.get(f"http://rebind.test:{port}/secret", robots=False)
    assert hits == []


def test_the_proxy_relays_plain_http_to_the_vetted_address(local_http, proxy_for):
    port, hits = local_http
    proxy = proxy_for(lambda host: ["127.0.0.1"])
    reply = through(proxy, f"GET http://venue.test:{port}/shows?page=2 HTTP/1.1\r\nHost: venue.test:{port}\r\nProxy-Connection: keep-alive\r\n\r\n")
    assert b" 200 " in reply.split(b"\r\n")[0] and reply.endswith(b"hello from the local server")
    assert hits == [("/shows?page=2", f"venue.test:{port}", None)]  # origin-form path; proxy-only headers removed
    assert proxy.refused == []


def test_the_proxy_tunnels_connect_requests(local_http, proxy_for):
    port, hits = local_http
    proxy = proxy_for(lambda host: ["127.0.0.1"])
    reply = through(proxy, f"CONNECT venue.test:{port} HTTP/1.1\r\nHost: venue.test:{port}\r\n\r\n", then=b"GET /through-the-tunnel HTTP/1.0\r\n\r\n")
    assert reply.startswith(b"HTTP/1.1 200 Connection established") and reply.endswith(b"hello from the local server")
    assert hits[0][0] == "/through-the-tunnel"


def test_the_proxy_refuses_whatever_the_vetting_refuses(local_http, proxy_for):
    port, hits = local_http
    proxy = proxy_for(refuse)
    plain = through(proxy, f"GET http://127.0.0.1:{port}/secret HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n")
    tunnel = through(proxy, f"CONNECT 127.0.0.1:{port} HTTP/1.1\r\n\r\n")
    assert plain.startswith(b"HTTP/1.1 403") and tunnel.startswith(b"HTTP/1.1 403")
    assert hits == [] and proxy.refused == ["127.0.0.1", "127.0.0.1"]


def test_the_proxy_rejects_requests_it_cannot_route(local_http, proxy_for):
    port, hits = local_http
    proxy = proxy_for(lambda host: ["127.0.0.1"])
    assert through(proxy, "GET /no-host HTTP/1.1\r\n\r\n").startswith(b"HTTP/1.1 400")
    assert through(proxy, "CONNECT nowhere HTTP/1.1\r\n\r\n").startswith(b"HTTP/1.1 400")
    assert through(proxy, f"GET ftp://127.0.0.1:{port}/x HTTP/1.1\r\n\r\n").startswith(b"HTTP/1.1 400")
    assert through(proxy, "nonsense\r\n\r\n").startswith(b"HTTP/1.1 400")
    assert hits == []


def test_the_proxy_reports_an_unreachable_host(proxy_for):
    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    port = closed.getsockname()[1]
    closed.close()  # nothing listens here now
    proxy = proxy_for(lambda host: ["127.0.0.1"])
    assert through(proxy, f"CONNECT venue.test:{port} HTTP/1.1\r\n\r\n").startswith(b"HTTP/1.1 502")


# -- limits enforced where the bytes arrive ---------------------------------------


@pytest.fixture
def raw_server():
    """A bare socket server: ``serve(script)`` runs ``script(connection)`` for each connection it accepts."""
    listeners: list[socket.socket] = []
    accepted: list[int] = []

    def serve(script):
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        listeners.append(listener)

        def handle(conn):
            try:
                conn.settimeout(5)
                conn.recv(65536)  # the request
                script(conn)
            except OSError:
                pass  # the client hung up, which is what these tests are waiting for
            finally:
                conn.close()

        def loop():
            while True:
                try:
                    conn, _ = listener.accept()
                except OSError:
                    return
                accepted.append(1)
                threading.Thread(target=handle, args=(conn,), daemon=True).start()

        threading.Thread(target=loop, daemon=True).start()
        return f"http://127.0.0.1:{listener.getsockname()[1]}/", accepted

    yield serve
    for listener in listeners:
        listener.close()


def local_fetcher(**options):
    return Fetcher(user_agent="test", delay=0, backoff=0, allow_private=True, respect_robots=False, **options)


def test_headers_that_never_end_are_cut_off_and_not_retried(raw_server):
    def drip(conn):
        conn.sendall(b"HTTP/1.1 200 OK\r\n")
        while True:  # one header line at a time, each well inside the per-read timeout
            conn.sendall(b"X-Pad: aaaaaaaa\r\n")
            time.sleep(0.05)

    url, accepted = raw_server(drip)
    started = time.monotonic()
    with local_fetcher(timeout=0.5, retries=2) as fetcher:
        with pytest.raises(FetchError, match="took longer than 2s"):
            fetcher.get(url)
    assert time.monotonic() - started < 4 and len(accepted) == 1  # one attempt: a spent budget is final


def test_endless_interim_responses_are_cut_off(raw_server):
    def interim(conn):
        while True:
            conn.sendall(b"HTTP/1.1 102 Processing\r\n\r\n")
            time.sleep(0.02)

    url, accepted = raw_server(interim)
    started = time.monotonic()
    with local_fetcher(timeout=0.5, retries=2) as fetcher:
        with pytest.raises(FetchError):
            fetcher.get(url)
    assert time.monotonic() - started < 4 and len(accepted) == 1


def test_a_compressed_body_that_never_yields_anything_still_counts_against_the_size_limit(raw_server):
    def endless_name(conn):
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Encoding: gzip\r\nConnection: close\r\n\r\n")
        conn.sendall(b"\x1f\x8b\x08\x08\x00\x00\x00\x00\x00\x03")  # a gzip header announcing a file name...
        while True:
            conn.sendall(b"a" * 65536)  # ...that never ends, so the decoder takes bytes in and gives none out

    url, accepted = raw_server(endless_name)
    started = time.monotonic()
    with local_fetcher(timeout=5, retries=2) as fetcher:
        with pytest.raises(FetchError, match="larger than 100000 bytes"):
            fetcher.get(url, max_bytes=100_000)
    assert time.monotonic() - started < 5 and len(accepted) == 1


def test_an_ordinary_slow_response_inside_the_budget_is_read_whole(raw_server):
    def slow(conn):
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 6\r\n\r\n")
        for byte in b"shows!":
            time.sleep(0.05)
            conn.sendall(bytes([byte]))

    url, _ = raw_server(slow)
    with local_fetcher(timeout=1) as fetcher:
        assert fetcher.get(url).body == b"shows!"
        assert fetcher.get(url).body == b"shows!"  # the budget starts afresh for each request


def test_stopping_the_proxy_ends_its_threads_and_connections(local_http):
    port, _ = local_http
    proxy = GuardProxy(lambda host: ["127.0.0.1"], idle_timeout=60)
    proxy.start()
    proxy_port = int(proxy.url.rsplit(":", 1)[1])
    before = threading.active_count()
    silent = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)  # connects and says nothing
    tunnel = socket.create_connection(("127.0.0.1", proxy_port), timeout=5)
    tunnel.sendall(f"CONNECT venue.test:{port} HTTP/1.1\r\n\r\n".encode())
    assert tunnel.recv(4096).startswith(b"HTTP/1.1 200")  # an open tunnel, idle
    accept_thread = proxy._thread
    proxy.stop()
    try:
        assert silent.recv(1) == b"" and tunnel.recv(1) == b""  # both ended at once, not after the idle timeout
    except ConnectionError:
        pass  # a reset says the same thing
    finally:
        silent.close()
        tunnel.close()
    deadline = time.monotonic() + 3
    while threading.active_count() > before and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not accept_thread.is_alive() and threading.active_count() <= before
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", proxy_port), timeout=1)
