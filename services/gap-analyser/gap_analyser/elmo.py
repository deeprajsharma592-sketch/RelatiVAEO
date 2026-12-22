"""Read-only client for Elmo's public REST API.

The analyser deliberately uses only documented GET endpoints. It never creates,
updates, deletes, or triggers anything inside Elmo.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from .models import Prompt, PromptPerformance, PromptSnapshot, RunDetail, RunSummary


class ElmoError(RuntimeError):
    pass


def floor_15_minutes(value: datetime) -> datetime:
    value = value.astimezone(timezone.utc)
    return value.replace(minute=(value.minute // 15) * 15, second=0, microsecond=0)


def iso_z(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def analysis_window(days: int, now: datetime | None = None) -> tuple[datetime, datetime]:
    now = now or datetime.now(timezone.utc)
    end = floor_15_minutes(now) + timedelta(minutes=15)
    start = end - timedelta(days=max(1, days))
    return start, end


class ElmoClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        brand_id: str = "relativ",
        client: httpx.AsyncClient | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key.strip()
        self.brand_id = brand_id
        self._client = client
        self._owns_client = client is None
        self.timeout = timeout
        if not self.api_key:
            raise ElmoError("Elmo API key is empty")

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if not path.startswith("/"):
            path = "/" + path
        url = f"{self.base_url}{path}"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Accept": "application/json",
            "User-Agent": "RelatiV-AEO-GapAnalyser/1.0",
        }
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                client = await self._get_client()
                response = await client.get(url, params=params, headers=headers, timeout=self.timeout)
                if response.status_code == 429:
                    retry_after = response.headers.get("Retry-After")
                    delay = float(retry_after) if retry_after and retry_after.isdigit() else 1.5 * (attempt + 1)
                    await asyncio.sleep(min(delay, 10.0))
                    last_error = ElmoError("Elmo rate limited the request")
                    continue
                if response.status_code >= 500:
                    await asyncio.sleep(1.0 * (attempt + 1))
                    last_error = ElmoError(f"Elmo returned HTTP {response.status_code}")
                    continue
                if response.status_code >= 400:
                    detail = response.text[:300]
                    raise ElmoError(f"Elmo GET {path} failed ({response.status_code}): {detail}")
                return response.json()
            except ElmoError:
                raise
            except (httpx.HTTPError, ValueError) as exc:
                last_error = exc
                await asyncio.sleep(0.5 * (attempt + 1))
        raise ElmoError(f"Elmo GET {path} failed after retries: {last_error}")

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout)
        return self._client

    async def list_prompts(self) -> list[Prompt]:
        payload = await self._get("/api/v1/prompts", {"brandId": self.brand_id, "limit": 100})
        return [Prompt.from_api(row) for row in (payload.get("data") or []) if isinstance(row, dict)]

    async def prompt_performance(self, start: datetime, end: datetime) -> list[PromptPerformance]:
        payload = await self._get(
            f"/api/v1/brands/{self.brand_id}/prompt-performance",
            {"start": iso_z(start), "end": iso_z(end)},
        )
        return [PromptPerformance.from_api(row) for row in (payload.get("data") or []) if isinstance(row, dict)]

    async def snapshot(
        self,
        prompt_id: str,
        start: datetime,
        end: datetime,
        k_mentions: int = 10,
        k_citations: int = 20,
    ) -> PromptSnapshot:
        payload = await self._get(
            f"/api/v1/prompts/{prompt_id}/snapshot",
            {
                "startDate": start.date().isoformat(),
                "endDate": end.date().isoformat(),
                "kMentions": max(1, min(50, k_mentions)),
                "kCitations": max(1, min(50, k_citations)),
            },
        )
        return PromptSnapshot.from_api(payload)

    async def list_runs(
        self,
        prompt_id: str,
        start: datetime,
        end: datetime,
        limit: int = 20,
        max_pages: int = 3,
    ) -> list[RunSummary]:
        runs: list[RunSummary] = []
        page = 1
        while page <= max_pages:
            payload = await self._get(
                f"/api/v1/prompts/{prompt_id}/runs",
                {"start": iso_z(start), "end": iso_z(end), "page": page, "limit": min(100, max(1, limit))},
            )
            rows = [RunSummary.from_api(row) for row in (payload.get("data") or []) if isinstance(row, dict)]
            runs.extend(rows)
            pagination = payload.get("pagination") or {}
            total_pages = int(pagination.get("totalPages") or 1)
            if page >= total_pages or not rows:
                break
            page += 1
        return runs

    async def get_run(self, prompt_id: str, run_id: str) -> RunDetail:
        payload = await self._get(f"/api/v1/prompts/{prompt_id}/runs/{run_id}")
        return RunDetail.from_api(payload)

    async def citations_urls(self, start: datetime, end: datetime, limit: int = 100) -> list[dict[str, Any]]:
        payload = await self._get(
            f"/api/v1/brands/{self.brand_id}/citations/urls",
            {"start": iso_z(start), "end": iso_z(end), "limit": min(200, max(1, limit))},
        )
        return [row for row in (payload.get("data") or []) if isinstance(row, dict)]

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None
