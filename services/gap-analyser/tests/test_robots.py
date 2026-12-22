"""Tests for robots.txt policy decisions and per-domain rate limiting."""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from gap_analyser.robots import DomainRateLimiter, RobotsPolicy

pytestmark = pytest.mark.anyio

USER_AGENT = "RelatiV-TestBot/1.0"


def _policy(
    body: str,
    status: int = 200,
    *,
    cache_dir: Path | None = None,
    respect_robots: bool = True,
    user_agent: str = USER_AGENT,
    calls: list[str] | None = None,
) -> RobotsPolicy:
    calls = calls if calls is not None else []

    async def fetcher(url: str) -> tuple[int, str]:
        calls.append(url)
        return status, body

    return RobotsPolicy(
        user_agent=user_agent,
        cache_dir=cache_dir,
        respect_robots=respect_robots,
        fetcher=fetcher,
    )


async def test_allow_and_disallow_rules() -> None:
    body = "User-agent: *\nDisallow: /admin\n"
    calls: list[str] = []
    policy = _policy(body, calls=calls)

    allowed = await policy.can_fetch("https://example.com/blog/post")
    denied = await policy.can_fetch("https://example.com/admin/secret")

    assert allowed.allowed is True
    assert allowed.reason == "allowed by robots.txt"
    assert denied.allowed is False
    assert "disallowed" in denied.reason
    assert calls == ["https://example.com/robots.txt"]


async def test_wildcard_rules() -> None:
    body = "User-agent: *\nDisallow: /*.pdf$\nDisallow: /private*\nAllow: /private/ok\n"
    policy = _policy(body)

    assert (await policy.can_fetch("https://example.com/paper.pdf")).allowed is False
    assert (await policy.can_fetch("https://example.com/docs/a.pdf")).allowed is False
    assert (await policy.can_fetch("https://example.com/private-1")).allowed is False
    assert (await policy.can_fetch("https://example.com/private/ok")).allowed is True
    assert (await policy.can_fetch("https://example.com/public")).allowed is True


async def test_user_agent_specific_rules_and_crawl_delay() -> None:
    body = (
        "User-agent: RelatiV-TestBot\n"
        "Disallow: /private\n"
        "Crawl-delay: 2\n"
        "Sitemap: https://example.com/sitemap.xml\n"
        "\n"
        "User-agent: *\n"
        "Disallow: /\n"
    )
    ours = _policy(body)
    other = _policy(body, user_agent="OtherBot/2.0")

    assert (await ours.can_fetch("https://example.com/public")).allowed is True
    denied = await ours.can_fetch("https://example.com/private/page")
    assert denied.allowed is False
    assert denied.crawl_delay == 2.0

    allowed = await ours.can_fetch("https://example.com/public")
    assert allowed.crawl_delay == 2.0
    assert allowed.sitemap == "https://example.com/sitemap.xml"

    # The wildcard group disallows the other bot entirely.
    assert (await other.can_fetch("https://example.com/public")).allowed is False


async def test_404_allows_everything() -> None:
    policy = _policy("Not Found", status=404)

    decision = await policy.can_fetch("https://example.com/anything")

    assert decision.allowed is True
    assert decision.reason == "allowed by robots.txt"


@pytest.mark.parametrize("status", [401, 403])
async def test_unauthorized_and_forbidden_disallow(status: int) -> None:
    policy = _policy("", status=status)

    decision = await policy.can_fetch("https://example.com/page")

    assert decision.allowed is False
    assert "disallowed" in decision.reason


@pytest.mark.parametrize("status", [500, 503])
async def test_server_errors_disallow(status: int) -> None:
    policy = _policy("", status=status)

    decision = await policy.can_fetch("https://example.com/page")

    assert decision.allowed is False
    assert "disallowed" in decision.reason


async def test_network_error_disallows() -> None:
    calls: list[str] = []

    async def fetcher(url: str) -> tuple[int, str]:
        calls.append(url)
        raise RuntimeError("connection refused")

    policy = RobotsPolicy(user_agent=USER_AGENT, fetcher=fetcher)

    decision = await policy.can_fetch("https://example.com/page")

    assert decision.allowed is False
    assert calls == ["https://example.com/robots.txt"]


async def test_memory_cache_avoids_second_fetch() -> None:
    calls: list[str] = []
    policy = _policy("User-agent: *\nAllow: /\n", calls=calls)

    first = await policy.can_fetch("https://example.com/one")
    second = await policy.can_fetch("https://example.com/two")

    assert first.allowed is True
    assert second.allowed is True
    assert len(calls) == 1


async def test_disk_cache_is_reused_across_instances(tmp_path: Path) -> None:
    cache_dir = tmp_path / "robots-cache"
    calls: list[str] = []
    first_policy = _policy("User-agent: *\nDisallow: /secret\n", cache_dir=cache_dir, calls=calls)

    assert (await first_policy.can_fetch("https://example.com/secret")).allowed is False
    assert len(calls) == 1
    assert list(cache_dir.glob("*.json")), "expected a robots.txt disk cache entry"

    second_policy = _policy("User-agent: *\nAllow: /\n", cache_dir=cache_dir, calls=calls)

    # The cached (disallow) copy must win; the new fetcher body is never read.
    assert (await second_policy.can_fetch("https://example.com/secret")).allowed is False
    assert (await second_policy.can_fetch("https://example.com/public")).allowed is True
    assert len(calls) == 1


async def test_respect_robots_false_allows_without_fetching() -> None:
    calls: list[str] = []
    policy = _policy(
        "User-agent: *\nDisallow: /\n",
        respect_robots=False,
        calls=calls,
    )

    decision = await policy.can_fetch("https://example.com/private")

    assert decision.allowed is True
    assert decision.reason == "robots checking disabled"
    assert calls == []


async def test_rate_limiter_waits_between_calls() -> None:
    limiter = DomainRateLimiter(default_delay=0.05)

    started = time.monotonic()
    await limiter.wait("example.com")
    await limiter.wait("example.com")
    elapsed = time.monotonic() - started

    assert elapsed >= 0.04
    assert elapsed < 0.2


async def test_rate_limiter_does_not_wait_for_other_domains() -> None:
    limiter = DomainRateLimiter(default_delay=0.05)

    started = time.monotonic()
    await limiter.wait("example.com")
    await limiter.wait("other.example")
    elapsed = time.monotonic() - started

    assert elapsed < 0.05
