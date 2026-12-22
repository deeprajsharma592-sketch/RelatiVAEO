"""Crawl4AI client with robots.txt checks, per-domain throttling, and a cache.

Only pages that robots.txt allows are sent to Crawl4AI. The client is a thin
HTTP wrapper around the official Crawl4AI server container; it does not bundle
or modify Crawl4AI itself.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable

import httpx

from .citations import normalize_url
from .config import Settings
from .models import PageSnapshot, utc_now_iso
from .robots import DomainRateLimiter, RobotsPolicy


class Crawl4AIError(RuntimeError):
    pass


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in {"script", "style", "noscript", "svg"}:
            self._skip += 1
        elif tag.lower() in {"p", "br", "div", "section", "article", "li", "h1", "h2", "h3", "h4", "tr"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style", "noscript", "svg"} and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip and data.strip():
            self.parts.append(data)

    def text(self) -> str:
        return re.sub(r"\n{3,}", "\n\n", "".join(self.parts)).strip()


def _html_to_text(html: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(html or "")
    except Exception:
        return re.sub(r"<[^>]+>", " ", html or "")
    return parser.text()


def _extract_markdown(result: dict[str, Any]) -> str:
    markdown = result.get("markdown")
    if isinstance(markdown, str):
        return markdown
    if isinstance(markdown, dict):
        for key in ("fit_markdown", "raw_markdown", "markdown_with_citations", "markdown"):
            value = markdown.get(key)
            if isinstance(value, str) and value.strip():
                return value
    for key in ("fit_markdown", "raw_markdown", "markdown", "cleaned_html", "html"):
        value = result.get(key)
        if isinstance(value, str) and value.strip():
            if key in {"cleaned_html", "html"}:
                return _html_to_text(value)
            return value
    return ""


def _extract_metadata(result: dict[str, Any]) -> dict[str, Any]:
    for key in ("metadata", "meta"):
        value = result.get(key)
        if isinstance(value, dict):
            return value
    return {}


def _headings_from_markdown(markdown: str) -> list[str]:
    headings: list[str] = []
    for match in re.finditer(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$", markdown or "", re.MULTILINE):
        text = re.sub(r"[*_`]+", "", match.group(2)).strip()
        if text and text not in headings:
            headings.append(text)
    return headings[:40]


def _first_text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        for item in value:
            if isinstance(item, str) and item.strip():
                return item.strip()
    return ""


class Crawler:
    def __init__(
        self,
        settings: Settings,
        robots: RobotsPolicy | None = None,
        client: httpx.AsyncClient | None = None,
        rate_limiter: DomainRateLimiter | None = None,
    ) -> None:
        self.settings = settings
        self.robots = robots or RobotsPolicy(
            user_agent=settings.user_agent,
            cache_dir=settings.cache_dir / "robots",
            respect_robots=settings.respect_robots,
        )
        self._client = client
        self._owns_client = client is None
        self.rate_limiter = rate_limiter or DomainRateLimiter(default_delay=1.0)
        self._semaphore = asyncio.Semaphore(max(1, settings.crawl_concurrency))

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.settings.crawl_timeout_s, follow_redirects=True)
        return self._client

    def _cache_path(self, url: str) -> Path:
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
        return self.settings.cache_dir / "crawl" / f"{digest}.json"

    def _read_cache(self, url: str) -> PageSnapshot | None:
        path = self._cache_path(url)
        if not path.exists():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            fetched = float(raw.get("_cached_at") or 0)
            if time.time() - fetched > self.settings.crawl_cache_ttl_hours * 3600:
                return None
            raw.pop("_cached_at", None)
            return PageSnapshot.from_dict(raw)
        except (OSError, ValueError, json.JSONDecodeError, TypeError):
            return None

    def _write_cache(self, page: PageSnapshot) -> None:
        path = self._cache_path(page.url)
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = page.to_dict()
        payload["_cached_at"] = time.time()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        tmp.replace(path)

    def payload(self, url: str) -> dict[str, Any]:
        return {
            "urls": [url],
            "browser_config": {
                "type": "BrowserConfig",
                "params": {
                    "headless": True,
                    "user_agent": self.settings.user_agent,
                    "viewport": {"type": "dict", "value": {"width": 1366, "height": 900}},
                    "java_script_enabled": True,
                },
            },
            "crawler_config": {
                "type": "CrawlerRunConfig",
                "params": {
                    "cache_mode": "bypass",
                    "page_timeout": self.settings.page_timeout_ms,
                    "wait_until": "domcontentloaded",
                    "word_count_threshold": 20,
                    "excluded_tags": ["script", "style", "noscript", "svg", "iframe"],
                    "remove_overlay_elements": True,
                    "check_robots_txt": True,
                    "markdown_generator": {
                        "type": "DefaultMarkdownGenerator",
                        "params": {
                            "content_filter": {
                                "type": "PruningContentFilterLXML",
                                "params": {"threshold": 0.45},
                            }
                        },
                    },
                },
            },
        }

    async def crawl_many(self, urls: Iterable[str], concurrency: int = 3) -> dict[str, PageSnapshot]:
        normalized: list[str] = []
        seen: set[str] = set()
        for raw in urls:
            url = normalize_url(raw)
            if url and url not in seen:
                seen.add(url)
                normalized.append(url)
        if not normalized:
            return {}
        self._semaphore = asyncio.Semaphore(max(1, concurrency))

        async def one(url: str) -> tuple[str, PageSnapshot]:
            try:
                page = await self.crawl_one(url)
            except Exception as exc:
                page = PageSnapshot(
                    url=url,
                    final_url=url,
                    status_code=0,
                    error=f"{type(exc).__name__}: {exc}",
                    fetched_at=utc_now_iso(),
                )
            return url, page

        results = await asyncio.gather(*(one(url) for url in normalized))
        return dict(results)

    async def crawl_one(self, url: str, force: bool = False) -> PageSnapshot:
        normalized = normalize_url(url)
        if not normalized:
            return PageSnapshot(url=url, final_url=url, status_code=0, error="invalid URL")

        decision = await self.robots.can_fetch(normalized)
        if not decision.allowed:
            return PageSnapshot(
                url=normalized,
                final_url=normalized,
                status_code=0,
                error=f"robots: {decision.reason}",
                robots_allowed=False,
                robots_reason=decision.reason,
            )

        if not force:
            cached = self._read_cache(normalized)
            if cached is not None:
                return cached

        await self.rate_limiter.wait(
            httpx.URL(normalized).host or "",
            decision.crawl_delay or 1.0,
        )

        async with self._semaphore:
            payload = await self._post_crawl(normalized, full=True)
            if payload is None:
                payload = await self._post_crawl(normalized, full=False)
        if payload is None:
            page = PageSnapshot(
                url=normalized,
                final_url=normalized,
                status_code=0,
                error="Crawl4AI request failed",
                fetched_at=utc_now_iso(),
            )
            return page

        page = self._parse_payload(payload, normalized)
        if page.ok or page.status_code in {403, 404, 410, 429}:
            self._write_cache(page)
        return page

    async def _post_crawl(self, url: str, full: bool) -> dict[str, Any] | None:
        headers = {"Content-Type": "application/json"}
        if self.settings.crawl4ai_token:
            headers["Authorization"] = f"Bearer {self.settings.crawl4ai_token}"
        payload = self.payload(url) if full else {"urls": [url]}
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                client = await self._get_client()
                response = await client.post(
                    f"{self.settings.crawl4ai_url}/crawl",
                    json=payload,
                    headers=headers,
                )
                if response.status_code in {400, 422} and full:
                    return None
                if response.status_code == 401:
                    raise Crawl4AIError("Crawl4AI rejected the API token")
                if response.status_code == 429:
                    await asyncio.sleep(2.0 * (attempt + 1))
                    continue
                if response.status_code >= 500:
                    await asyncio.sleep(1.0 * (attempt + 1))
                    continue
                if response.status_code >= 400:
                    raise Crawl4AIError(f"Crawl4AI HTTP {response.status_code}: {response.text[:300]}")
                return response.json()
            except Crawl4AIError:
                raise
            except (httpx.HTTPError, ValueError) as exc:
                last_error = exc
                await asyncio.sleep(1.0 * (attempt + 1))
        if last_error:
            raise Crawl4AIError(f"Crawl4AI request failed: {last_error}")
        return None

    def _parse_payload(self, payload: dict[str, Any], requested_url: str) -> PageSnapshot:
        results = payload.get("results") or payload.get("data") or []
        result = results[0] if isinstance(results, list) and results else payload
        if not isinstance(result, dict):
            return PageSnapshot(url=requested_url, final_url=requested_url, status_code=0, error="Unexpected Crawl4AI response")

        error = result.get("error_message") or result.get("error")
        success = result.get("success")
        status = result.get("status_code") or result.get("status") or (200 if success else 0)
        try:
            status = int(status)
        except (TypeError, ValueError):
            status = 0
        final_url = normalize_url(str(result.get("redirected_url") or result.get("url") or requested_url)) or requested_url
        markdown = _extract_markdown(result)
        if len(markdown) > self.settings.crawl_max_chars:
            markdown = markdown[: self.settings.crawl_max_chars]
        metadata = _extract_metadata(result)
        title = (
            _first_text(metadata.get("title"))
            or _first_text(metadata.get("og:title"))
            or _first_text(result.get("title"))
        )
        description = (
            _first_text(metadata.get("description"))
            or _first_text(metadata.get("og:description"))
            or _first_text(result.get("description"))
        )
        headings = result.get("headings") if isinstance(result.get("headings"), list) else []
        headings = [str(h) for h in headings if str(h).strip()]
        if not headings:
            headings = _headings_from_markdown(markdown)
        word_count = len(re.findall(r"\b\w+\b", markdown))
        if success is False and not error:
            error = "Crawl4AI reported failure"
        if status >= 400 and not error:
            error = f"HTTP {status}"
        if not markdown.strip() and not error:
            error = "Crawl4AI returned no markdown"
        return PageSnapshot(
            url=requested_url,
            final_url=final_url,
            status_code=status,
            title=title,
            meta_description=description,
            markdown=markdown,
            headings=headings,
            word_count=word_count,
            fetched_at=utc_now_iso(),
            crawler="crawl4ai",
            error=str(error) if error else None,
        )

    async def health(self) -> dict[str, Any]:
        client = await self._get_client()
        headers = {}
        if self.settings.crawl4ai_token:
            headers["Authorization"] = f"Bearer {self.settings.crawl4ai_token}"
        response = await client.get(f"{self.settings.crawl4ai_url}/health", headers=headers)
        response.raise_for_status()
        return response.json()

    async def close(self) -> None:
        await self.robots.close()
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None
