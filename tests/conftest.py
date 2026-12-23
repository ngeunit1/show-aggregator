"""Shared test helpers. Nothing here touches the network."""

from __future__ import annotations

import datetime as dt
from typing import Callable

import httpx
import pytest

from show_aggregator.fetch import Fetcher
from show_aggregator.spec import Spec, parse_spec

NOW = dt.datetime(2026, 12, 22, 15, 0, tzinfo=dt.timezone.utc)  # 10:00 in New York


def venue(id: str = "club", city: str = "rivertown", type: str = "tribe", url: str = "https://club.example", **extra) -> dict:
    source = {"type": type, "url": url, **extra.pop("source", {})}
    return {"id": id, "name": extra.pop("name", id.replace("-", " ").title()), "city": city, "source": source, **extra}


def make_spec(*venues: dict, **top) -> Spec:
    data = {
        "title": "Test Shows",
        "regions": {"metro": {"name": "Metro", "cities": {"rivertown": {"name": "Rivertown"}, "hillside": {"name": "Hillside"}}}},
        "venues": list(venues) or [venue()],
        **top,
    }
    return parse_spec(data)


class Site:
    """An in-memory web: maps URLs to responses for httpx.MockTransport."""

    def __init__(self) -> None:
        self.routes: dict[str, Callable[[httpx.Request], httpx.Response] | httpx.Response] = {}
        self.requests: list[httpx.Request] = []

    def add(self, url: str, body: str | bytes = "", *, status: int = 200, content_type: str = "text/html; charset=utf-8", headers: dict | None = None) -> None:
        content = body.encode("utf-8") if isinstance(body, str) else body
        self.routes[url] = httpx.Response(status, content=content, headers={"content-type": content_type, **(headers or {})})

    def handle(self, url: str, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        self.routes[url] = handler

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        route = self.routes.get(url)
        if route is None:
            route = self.routes.get(url.split("?")[0])
        if route is None:
            return httpx.Response(404, content=b"not found", headers={"content-type": "text/plain"})
        if callable(route):
            return route(request)
        return httpx.Response(route.status_code, content=route.content, headers=route.headers)

    def urls(self) -> list[str]:
        return [str(r.url) for r in self.requests]

    def fetcher(self, **options) -> Fetcher:
        settings = dict(user_agent="show-aggregator/0.1 (test)", delay=0, retries=2, backoff=0, resolver=lambda host: ["93.184.216.34"], sleep=lambda s: None)
        settings.update(options)
        return Fetcher(transport=httpx.MockTransport(self), **settings)


@pytest.fixture
def site() -> Site:
    return Site()


@pytest.fixture
def now() -> dt.datetime:
    return NOW


def pytest_collection_modifyitems(config, items):
    """Live tests reach the internet and spend API credits: run them only on request (-m live)."""
    if "live" in (config.getoption("-m") or ""):
        return
    skip = pytest.mark.skip(reason="live test; run with: pytest -m live")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip)
