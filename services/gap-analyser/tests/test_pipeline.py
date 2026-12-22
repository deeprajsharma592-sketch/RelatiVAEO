"""End-to-end pipeline tests with fake Elmo, crawler, and LLM."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gap_analyser.analyse import AnalysisOptions, GapAnalyser  # noqa: E402
from gap_analyser.budget import BudgetGuard, SpendCapReached  # noqa: E402
from gap_analyser.llm import DraftResult  # noqa: E402
from gap_analyser.models import (  # noqa: E402
    Citation,
    MentionEntry,
    PageSnapshot,
    Prompt,
    PromptPerformance,
    PromptSnapshot,
    RunDetail,
    RunSummary,
)

NOW = datetime(2026, 12, 23, 2, 30, tzinfo=timezone.utc)
SITEMAP = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>https://www.relativclips.com/</loc></url>
  <url><loc>https://www.relativclips.com/plans</loc></url>
  <url><loc>https://www.relativclips.com/use-cases/podcasters</loc></url>
  <url><loc>https://www.relativclips.com/blog/relativ-vs-opusclip</loc></url>
</urlset>
"""


def page(url: str, title: str, markdown: str) -> PageSnapshot:
    return PageSnapshot(
        url=url,
        final_url=url,
        status_code=200,
        title=title,
        meta_description=f"{title} description",
        markdown=markdown,
        headings=[title],
        word_count=len(markdown.split()),
    )


class FakeElmo:
    def __init__(self) -> None:
        self.prompt = Prompt(id="prompt-1", value="What do podcasters use to clip long interviews?", tags=["podcasters"], country="US")
        self.detail = RunDetail(
            summary=RunSummary(
                id="run-1",
                prompt_id=self.prompt.id,
                model="deepseek",
                brand_mentioned=False,
                competitors_mentioned=["Opus Clip", "Vizard"],
                citation_count=2,
                web_search_enabled=False,
            ),
            answer_text="Opus Clip and Vizard are often used. Vizard is good for long interviews.",
            citations=[
                Citation(url="https://vizard.ai/", domain="vizard.ai", title="Vizard"),
                Citation(url="https://opus.pro/", domain="opus.pro", title="Opus Clip"),
            ],
        )

    async def list_prompts(self):
        return [self.prompt]

    async def prompt_performance(self, start, end):
        return [
            PromptPerformance(
                prompt_id=self.prompt.id,
                value=self.prompt.value,
                tags=self.prompt.tags,
                total_runs=5,
                brand_mention_rate=0.0,
                competitor_mention_rate=1.0,
            )
        ]

    async def snapshot(self, prompt_id, start, end, k_mentions=10, k_citations=20):
        return PromptSnapshot(
            prompt_id=prompt_id,
            prompt_value=self.prompt.value,
            brand_mentions_total=0,
            competitor_mentions_total=2,
            mentions_top=[MentionEntry("Opus Clip", 3), MentionEntry("Vizard", 2)],
            citations_total=2,
            brand_citations_total=0,
            competitor_citations_total=2,
            cited_urls_top=[
                Citation(url="https://vizard.ai/", domain="vizard.ai", title="Vizard", count=2),
                Citation(url="https://opus.pro/", domain="opus.pro", title="Opus Clip", count=1),
            ],
        )

    async def list_runs(self, prompt_id, start, end, limit=10, max_pages=1):
        return [self.detail.summary]

    async def get_run(self, prompt_id, run_id):
        return self.detail


class FakeCrawler:
    def __init__(self) -> None:
        self.pages = {
            "https://www.relativclips.com/": page(
                "https://www.relativclips.com/",
                "RelatiV",
                "RelatiV turns long videos into captioned vertical clips. Start with two free clips.",
            ),
            "https://www.relativclips.com/plans": page(
                "https://www.relativclips.com/plans",
                "RelatiV plans",
                "RelatiV Go is $11.99 per month. Pro Studio is $24.99 once. Max is $49.99 per month.",
            ),
            "https://www.relativclips.com/use-cases/podcasters": page(
                "https://www.relativclips.com/use-cases/podcasters",
                "RelatiV for podcasters",
                "RelatiV clips podcasts. It does not yet answer the 60-minute source question directly.",
            ),
            "https://www.relativclips.com/blog/relativ-vs-opusclip": page(
                "https://www.relativclips.com/blog/relativ-vs-opusclip",
                "RelatiV vs OpusClip",
                "RelatiV compares clip selection by creator taste with OpusClip prompts.",
            ),
            "https://vizard.ai/": page(
                "https://vizard.ai/",
                "Vizard AI",
                "Vizard turns long videos into clips. Vizard is good for long interviews. It has a generous free tier.",
            ),
            "https://opus.pro/": page(
                "https://opus.pro/",
                "Opus Clip",
                "Opus Clip turns long videos into short clips with captions and vertical framing.",
            ),
        }

    async def crawl_many(self, urls, concurrency=3):
        result = {}
        for url in urls:
            normalized = url.rstrip("/") + "/"
            result[url] = self.pages.get(url) or self.pages.get(normalized) or PageSnapshot(
                url=url, final_url=url, status_code=0, error="not in fake"
            )
        return result


class FakeLLM:
    def __init__(self, quote="Vizard is good for long interviews.", raise_cap=False) -> None:
        self.quote = quote
        self.raise_cap = raise_cap

    async def tag_brands(self, prompt, answer_excerpts, max_tokens=1200, temperature=0.1):
        if self.raise_cap:
            raise SpendCapReached("test cap")
        return ["Opus Clip", "Vizard"]

    async def diagnose_and_draft(self, prompt, brands, evidence_pages, brand_pages, max_tokens=4096, temperature=0.2):
        if self.raise_cap:
            raise SpendCapReached("test cap")
        return DraftResult(
            action_type="page_fix",
            target_url="https://www.relativclips.com/use-cases/podcasters",
            title="Make the podcast page answer the 60-minute question",
            diagnosis="The cited Vizard page directly addresses long interviews; the RelatiV podcast page does not.",
            evidence=[
                {
                    "url": "https://vizard.ai/",
                    "quote": self.quote,
                    "has": "A direct long-interview clipping claim.",
                    "we_lack": "A direct answer about 60-minute podcast sources.",
                }
            ],
            draft="# Podcast page fix\n\nAdd a section answering the 60-minute source question.\n\nUse only facts from the RelatiV pages.",
            confidence=0.8,
        )


def make_analyser(settings, fake_llm=None, fake_elmo=None):
    settings.sitemap_url = "https://www.relativclips.com/sitemap.xml"
    settings.data_dir = settings.root / "data"
    settings.cache_dir = settings.data_dir / "cache"
    settings.output_dir = settings.data_dir
    settings.ensure_dirs()

    transport = httpx.MockTransport(lambda request: httpx.Response(200, text=SITEMAP))
    http_client = httpx.AsyncClient(transport=transport)
    budget = BudgetGuard(
        gateway_url="http://gateway.test",
        phase_cap_usd=1.0,
        ledger_path=settings.data_dir / "ledger.json",
        fetch_budget=lambda: _budget(),
    )
    analyser = GapAnalyser(
        settings,
        fake_elmo or FakeElmo(),
        FakeCrawler(),
        fake_llm or FakeLLM(),
        budget,
        http_client=http_client,
        now=NOW,
        run_id="test-run",
    )
    return analyser, http_client


async def _budget():
    return {"cap_usd": 10.0, "spent_usd": 0.05, "remaining_usd": 9.95}


@pytest.mark.anyio
async def test_pipeline_writes_one_evidence_backed_action(settings):
    analyser, http_client = make_analyser(settings)
    try:
        result = await analyser.run(AnalysisOptions(ignore_off_peak=True))
    finally:
        await http_client.aclose()
    assert len(result.actions) == 1
    action = result.actions[0]
    assert action.status == "draft"
    assert action.type == "page_fix"
    assert action.evidence[0].url == "https://vizard.ai/"
    assert action.target_url == "https://www.relativclips.com/use-cases/podcasters"
    assert "60-minute" in action.draft
    actions_path = settings.output_dir / "latest" / "actions.json"
    assert actions_path.exists()
    payload = json.loads(actions_path.read_text())
    assert payload["actions"][0]["status"] == "draft"
    assert payload["actions"][0]["evidence"][0]["url"] == "https://vizard.ai/"


@pytest.mark.anyio
async def test_pipeline_rejects_quote_not_in_page(settings):
    analyser, http_client = make_analyser(settings, fake_llm=FakeLLM(quote="This sentence is not on the crawled page."))
    try:
        result = await analyser.run(AnalysisOptions(ignore_off_peak=True))
    finally:
        await http_client.aclose()
    assert result.actions == []
    assert any(s.reason == "evidence_rejected" for s in result.skipped)


@pytest.mark.anyio
async def test_pipeline_skips_when_local_mention_found(settings):
    elmo = FakeElmo()
    elmo.detail = RunDetail(
        summary=elmo.detail.summary,
        answer_text="RelatiV is a good option for podcasters.",
        citations=elmo.detail.citations,
    )
    analyser, http_client = make_analyser(settings, fake_elmo=elmo)
    try:
        result = await analyser.run(AnalysisOptions(ignore_off_peak=True))
    finally:
        await http_client.aclose()
    assert result.actions == []
    assert any(s.reason == "local_mention_detected" for s in result.skipped)


@pytest.mark.anyio
async def test_pipeline_stops_on_spend_cap(settings):
    analyser, http_client = make_analyser(settings, fake_llm=FakeLLM(raise_cap=True))
    try:
        result = await analyser.run(AnalysisOptions(ignore_off_peak=True))
    finally:
        await http_client.aclose()
    assert result.actions == []
    assert any(s.reason == "spend_cap_reached" for s in result.skipped)
    assert "stopped_reason" in result.stats
