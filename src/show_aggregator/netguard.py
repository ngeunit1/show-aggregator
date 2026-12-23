"""Keep the crawler's connections on the public internet.

Checking a URL's host before a request is not enough on its own: the name can
resolve to a different address by the time the connection is made, and a
headless browser resolves names and follows redirects by itself, out of reach
of any check made in Python. Both paths are therefore made to connect only to
an address that was vetted at connection time:

* plain HTTP requests go through :class:`PinnedBackend`, which resolves the
  host once, vets every address and connects to the vetted address;
* the headless browser is pointed at :class:`GuardProxy`, a loopback proxy
  that applies the same rule to every connection the browser opens: each
  redirect hop, frame, script and socket.
"""

from __future__ import annotations

import logging
import select
import socket
import threading
import time
from typing import Callable, Iterable
from urllib.parse import urlsplit

import httpcore
import httpx

log = logging.getLogger(__name__)

Vet = Callable[[str], list[str]]
"""Resolve a host and return the addresses it may be reached at, or raise if it may not be reached."""

MAX_HEAD = 64 * 1024
HOP_HEADERS = {b"proxy-connection", b"proxy-authorization", b"connection", b"keep-alive"}


class Deadline:
    """What the request in progress may still use, in time and in bytes, shared with the streams it reads.

    A per-read timeout alone lets a server keep a request open for ever by
    sending one byte at a time, and a size check on the decoded body alone
    never fires when the headers are endless or the decoder yields nothing.
    Both limits are therefore enforced where the bytes arrive.
    """

    def __init__(self) -> None:
        self.at: float | None = None
        self.bytes_left: int | None = None
        self.exceeded: str | None = None
        """"time" or "size" once a limit has stopped the request."""

    def start(self, seconds: float, max_bytes: int | None = None) -> None:
        self.at = time.monotonic() + seconds
        self.bytes_left = max_bytes
        self.exceeded = None

    def clear(self) -> None:
        self.at = None
        self.bytes_left = None

    def allow(self, timeout: float | None) -> float | None:
        """The time one socket operation may take: its own timeout, or what is left of the request's budget."""
        if self.at is None:
            return timeout
        left = self.at - time.monotonic()
        if left <= 0:
            self.exceeded = "time"
            raise httpcore.ReadTimeout("the request's overall time budget is spent")
        return left if timeout is None else min(timeout, left)

    def out_of_time(self) -> bool:
        """Whether the budget has run out, including by a last read that used up what was left of it."""
        return self.exceeded == "time" or (self.at is not None and time.monotonic() >= self.at - 0.01)

    def received(self, count: int) -> None:
        if self.bytes_left is None:
            return
        self.bytes_left -= count
        if self.bytes_left < 0:
            self.exceeded = "size"
            raise httpcore.ReadError("the response is larger than the size limit")


class _DeadlineStream(httpcore.NetworkStream):
    def __init__(self, stream: httpcore.NetworkStream, deadline: Deadline) -> None:
        self._stream = stream
        self._deadline = deadline

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        data = self._stream.read(max_bytes, timeout=self._deadline.allow(timeout))
        self._deadline.received(len(data))
        return data

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._stream.write(buffer, timeout=self._deadline.allow(timeout))

    def close(self) -> None:
        self._stream.close()

    def start_tls(self, ssl_context, server_hostname=None, timeout=None):  # type: ignore[no-untyped-def]
        inner = self._stream.start_tls(ssl_context, server_hostname=server_hostname, timeout=self._deadline.allow(timeout))
        return _DeadlineStream(inner, self._deadline)

    def get_extra_info(self, info: str):  # type: ignore[no-untyped-def]
        return self._stream.get_extra_info(info)


class PinnedBackend(httpcore.NetworkBackend):
    """Connects to the address that was vetted, not to whatever the name resolves to next."""

    def __init__(self, vet: Vet, deadline: Deadline | None = None) -> None:
        self._vet = vet
        self._deadline = deadline or Deadline()
        self._inner = httpcore.SyncBackend()

    def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):  # type: ignore[no-untyped-def]
        addresses = self._vet(host)  # raises for a host that must not be reached
        last: Exception | None = None
        for address in addresses:
            try:
                stream = self._inner.connect_tcp(
                    address, port, timeout=self._deadline.allow(timeout), local_address=local_address, socket_options=socket_options
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last = exc
            else:
                return _DeadlineStream(stream, self._deadline)
        raise last or httpcore.ConnectError(f"{host} did not resolve to any address")

    def connect_unix_socket(self, path, timeout=None, socket_options=None):  # type: ignore[no-untyped-def]
        raise httpcore.ConnectError("unix sockets are not used by the crawler")

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


def pinned_transport(vet: Vet, deadline: Deadline | None = None) -> httpx.HTTPTransport:
    """An httpx transport whose connections all pass through ``vet``.

    TLS still verifies the certificate against the URL's host name; only the
    TCP connection is pinned. Every socket read and write also honours
    ``deadline`` when the caller has started it.
    """
    transport = httpx.HTTPTransport(trust_env=False)  # no proxy from the environment: it would do its own lookups
    if not isinstance(getattr(transport, "_pool", None), httpcore.ConnectionPool):
        raise RuntimeError("this version of httpx is laid out differently; the pinned transport needs updating")
    transport._pool.close()
    transport._pool = httpcore.ConnectionPool(
        ssl_context=httpx.create_ssl_context(trust_env=False),
        max_connections=20,
        max_keepalive_connections=10,
        keepalive_expiry=5.0,
        network_backend=PinnedBackend(vet, deadline),
    )
    return transport


def _reply(client: socket.socket, status: str) -> None:
    try:
        client.sendall(f"HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode("ascii"))
    except OSError:
        pass


def _read_head(client: socket.socket) -> tuple[bytes, bytes] | None:
    """The request head (through the blank line) and any bytes that arrived after it."""
    buffer = b""
    while b"\r\n\r\n" not in buffer:
        if len(buffer) > MAX_HEAD:
            return None
        chunk = client.recv(8192)
        if not chunk:
            return None
        buffer += chunk
    head, _, rest = buffer.partition(b"\r\n\r\n")
    return head, rest


def _relay(a: socket.socket, b: socket.socket, idle: float) -> None:
    """Copy bytes both ways until either side closes or the pair has been silent for ``idle`` seconds."""
    while True:
        readable, _, _ = select.select([a, b], [], [], idle)
        if not readable:
            return
        for sock in readable:
            data = sock.recv(65536)
            if not data:
                return
            (b if sock is a else a).sendall(data)


class GuardProxy:
    """A loopback HTTP proxy that only opens connections ``vet`` approves."""

    def __init__(self, vet: Vet, *, connect_timeout: float = 15.0, idle_timeout: float = 120.0) -> None:
        self._vet = vet
        self._connect_timeout = connect_timeout
        self._idle_timeout = idle_timeout
        self._listener: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stopped = False
        self._open: set[socket.socket] = set()
        self._lock = threading.Lock()
        self.refused: list[str] = []
        """Hosts the proxy declined to connect to, in order."""

    @property
    def url(self) -> str:
        assert self._listener is not None, "proxy not started"
        return f"http://127.0.0.1:{self._listener.getsockname()[1]}"

    def start(self) -> str:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(64)
        self._listener = listener
        self._stopped = False
        self._thread = threading.Thread(target=self._accept, args=(listener,), name="guard-proxy", daemon=True)
        self._thread.start()
        return self.url

    def stop(self) -> None:
        """Stop accepting and end every exchange in progress.

        Closing a socket does not wake a thread blocked on it; shutting it
        down does, so each socket is shut down first.
        """
        self._stopped = True
        listener, self._listener = self._listener, None
        with self._lock:
            sockets, self._open = list(self._open), set()
        for sock in ([listener] if listener is not None else []) + sockets:
            for action in (lambda: sock.shutdown(socket.SHUT_RDWR), sock.close):
                try:
                    action()
                except OSError:
                    pass
        thread, self._thread = self._thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2)

    # -- internals -------------------------------------------------------
    def _accept(self, listener: socket.socket) -> None:
        while True:
            try:
                client, _ = listener.accept()
            except OSError:
                return  # the listener was closed
            if self._stopped:
                client.close()
                return
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _track(self, sockets: Iterable[socket.socket], add: bool) -> None:
        with self._lock:
            for sock in sockets:
                (self._open.add if add else self._open.discard)(sock)

    def _connect(self, client: socket.socket, host: str, port: int) -> socket.socket | None:
        try:
            addresses = self._vet(host)
        except Exception as exc:  # the vetting function's refusal, whatever type it uses
            log.info("browser connection to %s:%s refused: %s", host, port, exc)  # routine for ad hosts a DNS filter blanks out
            self.refused.append(host)
            _reply(client, "403 Forbidden")
            return None
        for address in addresses:
            try:
                return socket.create_connection((address, port), timeout=self._connect_timeout)
            except OSError:
                continue
        _reply(client, "502 Bad Gateway")
        return None

    def _serve(self, client: socket.socket) -> None:
        upstream: socket.socket | None = None
        self._track([client], True)
        try:
            if self._stopped:
                return  # accepted just as the proxy was stopping
            client.settimeout(self._idle_timeout)
            parsed = _read_head(client)
            if parsed is None:
                return
            head, rest = parsed
            lines = head.split(b"\r\n")
            parts = lines[0].split(b" ")
            if len(parts) != 3:
                return _reply(client, "400 Bad Request")
            method, target, _version = parts
            if method.upper() == b"CONNECT":
                host, _, port = target.decode("latin-1").rpartition(":")
                if not host or not port.isdigit():
                    return _reply(client, "400 Bad Request")
                upstream = self._connect(client, host.strip("[]"), int(port))
                if upstream is None:
                    return
                client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            else:
                url = urlsplit(target.decode("latin-1"))
                if url.scheme != "http" or not url.hostname:
                    return _reply(client, "400 Bad Request")
                upstream = self._connect(client, url.hostname, url.port or 80)
                if upstream is None:
                    return
                path = (url.path or "/") + (f"?{url.query}" if url.query else "")
                kept = [line for line in lines[1:] if line.split(b":", 1)[0].strip().lower() not in HOP_HEADERS]
                request = b"\r\n".join([method + b" " + path.encode("latin-1") + b" HTTP/1.1", *kept, b"Connection: close"])
                upstream.sendall(request + b"\r\n\r\n")
            self._track([upstream], True)
            upstream.settimeout(self._idle_timeout)
            if rest:
                upstream.sendall(rest)
            _relay(client, upstream, self._idle_timeout)
        except (OSError, ValueError):
            pass  # a closed or reset connection ends the exchange
        finally:
            for sock in (client, upstream):
                if sock is not None:
                    self._track([sock], False)
                    try:
                        sock.close()
                    except OSError:
                        pass
