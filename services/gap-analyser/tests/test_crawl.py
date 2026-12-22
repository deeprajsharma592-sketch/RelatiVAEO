"""Tests for the Crawl4AI client: payloads, retries, parsing, robots, cache, auth."""

from __future__ import annotations

import json
from typing import Any, Callable

import httpx
import pytest

from gap_analyser.crawl import Crawler
from gap_analyser.config import Settings
from gap_analyser.robots import DomainRateLimiter, RobotsPolicy

pytestmark = pytest.mark.anyio

USER_AGENT = "RelatiV-TestBot/1.0"
ALLOW_ALL = "User-agent: *\nAllow: /\n"
DISALLOW_ALL = "User-agent: *\nDisallow: /\n"

Handler = Callable[[httpx.Request], httpx.Response]


def _robots(body: str = ALLOW_ALL) -> RobotsPolicy:
    calls: list[str] = []

    async def fetcher(url: str) -> tuple[int, str]:
        calls.append(url)
        return 200, body

    return RobotsPolicy(user_agent=USER_AGENT, fetcher=fetcher)


def _crawler(settings: Settings, handler: Handler, robots: RobotsPolicy | None = None) -> tuple[Crawler, httpx.AsyncClient]:
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    crawler = Crawler(
        settings,
        robots=robots or _robots(),
        client=client,
        rate_limiter=DomainRateLimiter(default_delay=0.0),
    )
    return crawler, client


def _success_payload(url: str, markdown: str = "## Overview\n\nRelatiV clips long videos into short highlights.\n") -> dict[str, Any]:
    return {
        "results": [
            {
                "url": url,
                "success": True,
                "status_code": 200,
                "markdown": {"fit_markdown": markdown, "raw_markdown": markdown + "\nRaw fallback."},
                "metadata": {
                    "title": "AI Video Clipping Guide",
                    "description": "A practical guide to clipping long videos into shorts.",
                },
                "headings": ["AI Video Clipping Guide", "Overview"],
            }
        ]
    }


async def test_full_payload_is_sent_then_retried_simplified_on_422(settings: Settings) -> None:
    url = "https://example.com/blog/ai-clipping"
    bodies: list[dict[str, Any]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert str(request.url) == "http://crawl.test/crawl"
        body = json.loads(request.content)
        bodies.append(body)
        if len(bodies) == 1:
            return httpx.Response(422, json={"detail": "unsupported crawler_config"})
        return httpx.Response(200, json=_success_payload(url))

    crawler, client = _crawler(settings, handler)
    try:
        page = await crawler.crawl_one(url)
    finally:
        await client.aclose()

    assert len(bodies) == 2
    first, retry = bodies
    assert first["urls"] == [url]
    assert first["browser_config"]["type"] == "BrowserConfig"
    assert first["browser_config"]["params"]["user_agent"] == settings.user_agent
    assert first["crawler_config"]["type"] == "CrawlerRunConfig"
    assert first["crawler_config"]["params"]["page_timeout"] == settings.page_timeout_ms
    assert retry == {"urls": [url]}
    assert page.ok is True


async def test_parses_realistic_crawl4ai_response(settings: Settings) -> None:
    url = "https://example.com/blog/ai-clipping"
    markdown = "## Overview\n\nRelatiV clips long videos into short highlights.\n"

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_success_payload(url, markdown=markdown))

    crawler, client = _crawler(settings, handler)
    try:
        page = await crawler.crawl_one(url)
    finally:
        await client.aclose()

    assert page.url == url
    assert page.final_url == url
    assert page.status_code == 200
    assert page.ok is True
    assert page.error is None
    assert page.markdown == markdown
    assert page.title == "AI Video Clipping Guide"
    assert page.meta_description == "A practical guide to clipping long videos into shorts."
    assert page.headings == ["AI Video Clipping Guide", "Overview"]
    assert page.word_count > 0
    assert page.crawler == "crawl4ai"


async def test_parses_top_level_markdown_response(settings: Settings) -> None:
    url = "https://example.com/standalone"
    payload = {
        "url": url,
        "success": True,
        "status_code": 200,
        "markdown": "# Top Level\n\nPlain markdown body without a results wrapper.",
        "metadata": {"title": "Top Level Page"},
    }

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=payload)

    crawler, client = _crawler(settings, handler)
    try:
        page = await crawler.crawl_one(url)
    finally:
        await client.aclose()

    assert page.ok is True
    assert page.markdown == payload["markdown"]
    assert page.title == "Top Level Page"
    assert page.headings == ["Top Level"]


async def test_robots_disallowed_url_never_calls_crawl4ai(settings: Settings) -> None:
    url = "https://example.com/private"
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_success_payload(url))

    crawler, client = _crawler(settings, handler, robots=_robots(DISALLOW_ALL))
    try:
        page = await crawler.crawl_one(url)
    finally:
        await client.aclose()

    assert requests == []
    assert page.ok is False
    assert page.status_code == 0
    assert page.robots_allowed is False
    assert page.error is not None and page.error.startswith("robots:")


async def test_second_crawl_one_call_uses_cache(settings: Settings) -> None:
    url = "https://example.com/cached"
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=_success_payload(url, markdown="# Cached\n\nBody text."))

    crawler, client = _crawler(settings, handler)
    try:
        first = await crawler.crawl_one(url)
        second = await crawler.crawl_one(url)
    finally:
        await client.aclose()

    assert first.ok is True
    assert second.ok is True
    assert second.markdown == first.markdown
    assert len(requests) == 1


async def test_auth_header_includes_bearer_token(settings: Settings) -> None:
    url = "https://example.com/auth"
    seen: list[str | None] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        if request.method == "GET" and request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        return httpx.Response(200, json=_success_payload(url))

    crawler, client = _crawler(settings, handler)
    try:
        page = await crawler.crawl_one(url)
        health = await crawler.health()
    finally:
        await client.aclose()

    assert page.ok is True
    assert health == {"status": "ok"}
    assert seen == [f"Bearer {settings.crawl4ai_token}", f"Bearer {settings.crawl4ai_token}"]


async def test_health_uses_get_health(settings: Settings) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert str(request.url) == "http://crawl.test/health"
        return httpx.Response(200, json={"status": "ok", "version": "0.7.0"})

    crawler, client = _crawler(settings, handler)
    try:
        result = await crawler.health()
    finally:
        await client.aclose()

    assert result == {"status": "ok", "version": "0.7.0"}


async def test_crawl_many_returns_dict_keyed_by_requested_url(settings: Settings) -> None:
    urls = ["https://alpha.example/one", "https://beta.example/two"]

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        url = body["urls"][0]
        return httpx.Response(200, json=_success_payload(url, markdown=f"# Page for {url}\n\nBody."))

    crawler, client = _crawler(settings, handler)
    try:
        pages = await crawler.crawl_many(urls)
    finally:
        await client.aclose()

    assert set(pages) == set(urls)
    for url in urls:
        assert pages[url].ok is True
        assert pages[url].url == url
        assert url in pages[url].markdown


async def test_error_payload_becomes_failed_snapshot(settings: Settings) -> None:
    url = "https://example.com/blocked"

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "url": url,
                        "success": False,
                        "status_code": 200,
                        "error_message": "Blocked by anti-bot challenge",
                        "markdown": "",
                    }
                ]
            },
        )

    crawler, client = _crawler(settings, handler)
    try:
        page = await crawler.crawl_one(url)
    finally:
        await client.aclose()

    assert page.ok is False
    assert page.error == "Blocked by anti-bot challenge"
