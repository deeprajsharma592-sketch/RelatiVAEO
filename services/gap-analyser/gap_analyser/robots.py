"""robots.txt policy and polite per-domain rate limiting.

The analyser only asks Crawl4AI to fetch a page after this policy allows it.
Failures are handled conservatively: a 401/403, a 5xx, or an unreachable
robots.txt means we do not crawl that origin.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Awaitable, Callable
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import httpx


@dataclass(frozen=True)
class RobotsDecision:
    allowed: bool
    reason: str
    crawl_delay: float = 0.0
    sitemap: str = ""


class RobotsPolicy:
    def __init__(
        self,
        user_agent: str,
        cache_dir: Path | None = None,
        cache_ttl_seconds: float = 86400.0,
        respect_robots: bool = True,
        timeout: float = 10.0,
        fetcher: Callable[[str], Awaitable[tuple[int, str]]] | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.user_agent = user_agent
        self.cache_dir = cache_dir
        self.cache_ttl_seconds = cache_ttl_seconds
        self.respect_robots = respect_robots
        self.timeout = timeout
        self._fetcher = fetcher
        self._client = client
        self._owns_client = client is None
        self._cache: dict[str, tuple[float, int, str]] = {}
        self._parsers: dict[str, RobotFileParser | None] = {}
        self._lock = asyncio.Lock()

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout, follow_redirects=True)
        return self._client

    async def _default_fetch(self, robots_url: str) -> tuple[int, str]:
        client = await self._get_client()
        response = await client.get(
            robots_url,
            headers={"User-Agent": self.user_agent, "Accept": "text/plain,*/*;q=0.5"},
        )
        return response.status_code, response.text[:512_000]

    def _cache_path(self, origin: str) -> Path | None:
        if not self.cache_dir:
            return None
        safe = origin.replace("://", "_").replace("/", "_").replace(":", "_")
        return self.cache_dir / f"{safe}.json"

    def _read_disk_cache(self, origin: str) -> tuple[float, int, str] | None:
        path = self._cache_path(origin)
        if not path or not path.exists():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            return float(raw["fetched_at"]), int(raw["status"]), str(raw["text"])
        except (OSError, KeyError, ValueError, json.JSONDecodeError):
            return None

    def _write_disk_cache(self, origin: str, fetched_at: float, status: int, text: str) -> None:
        path = self._cache_path(origin)
        if not path:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"fetched_at": fetched_at, "status": status, "text": text}), encoding="utf-8")
        tmp.replace(path)

    async def _load(self, origin: str) -> tuple[int, str]:
        now = time.time()
        cached = self._cache.get(origin)
        if cached and now - cached[0] < self.cache_ttl_seconds:
            return cached[1], cached[2]
        disk = self._read_disk_cache(origin)
        if disk and now - disk[0] < self.cache_ttl_seconds:
            self._cache[origin] = disk
            return disk[1], disk[2]

        fetcher = self._fetcher or self._default_fetch
        try:
            status, text = await fetcher(f"{origin}/robots.txt")
        except Exception:
            status, text = 0, ""
        self._cache[origin] = (now, status, text)
        self._write_disk_cache(origin, now, status, text)
        return status, text

    def _parser_for(self, origin: str, status: int, text: str) -> RobotFileParser | None:
        if origin in self._parsers:
            return self._parsers[origin]
        if not self.respect_robots:
            self._parsers[origin] = None
            return None
        if status in {401, 403}:
            parser = RobotFileParser()
            parser.set_url(f"{origin}/robots.txt")
            parser.parse(["User-agent: *", "Disallow: /"])
            self._parsers[origin] = parser
            return parser
        if status == 0 or status >= 500:
            parser = RobotFileParser()
            parser.set_url(f"{origin}/robots.txt")
            parser.parse(["User-agent: *", "Disallow: /"])
            self._parsers[origin] = parser
            return parser
        parser = RobotFileParser()
        parser.set_url(f"{origin}/robots.txt")
        if status in {404, 410} or not text.strip():
            parser.parse(["User-agent: *", "Allow: /"])
        else:
            parser.parse(text.splitlines())
        self._parsers[origin] = parser
        return parser

    async def can_fetch(self, url: str) -> RobotsDecision:
        if not self.respect_robots:
            return RobotsDecision(True, "robots checking disabled")
        try:
            parsed = urlparse(url)
        except ValueError:
            return RobotsDecision(False, "invalid URL")
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return RobotsDecision(False, "not an http(s) URL")
        origin = f"{parsed.scheme}://{parsed.netloc}"
        async with self._lock:
            status, text = await self._load(origin)
            parser = self._parser_for(origin, status, text)

        if parser is None:
            return RobotsDecision(True, "robots checking disabled")
        allowed = parser.can_fetch(self.user_agent, url)
        if not allowed:
            return RobotsDecision(False, "disallowed by robots.txt", crawl_delay=self._delay(parser))
        delay = self._delay(parser)
        sitemap = ""
        try:
            sitemaps = parser.site_maps() or []
            sitemap = sitemaps[0] if sitemaps else ""
        except Exception:
            sitemap = ""
        return RobotsDecision(True, "allowed by robots.txt", crawl_delay=delay, sitemap=sitemap)

    def _delay(self, parser: RobotFileParser) -> float:
        try:
            delay = parser.crawl_delay(self.user_agent)
        except Exception:
            delay = None
        if delay is None:
            try:
                delay = parser.crawl_delay("*")
            except Exception:
                delay = None
        return max(0.0, float(delay or 0.0))

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None


class DomainRateLimiter:
    def __init__(self, default_delay: float = 1.0) -> None:
        self.default_delay = max(0.0, default_delay)
        self._next: dict[str, float] = {}
        self._lock = asyncio.Lock()

    async def wait(self, domain: str, delay: float | None = None) -> None:
        domain = (domain or "").lower()
        delay = self.default_delay if delay is None else max(0.0, delay)
        async with self._lock:
            now = time.monotonic()
            next_at = self._next.get(domain, now)
            wait_for = max(0.0, next_at - now)
            self._next[domain] = max(now, next_at) + delay
        if wait_for > 0:
            await asyncio.sleep(wait_for)
