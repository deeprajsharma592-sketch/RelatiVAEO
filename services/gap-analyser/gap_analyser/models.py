"""Typed records shared by the Phase 2 gap analyser.

All records are deliberately plain dataclasses: they serialize to the JSON that
the report, the MCP server, and the outreach agent read, and they are easy to
construct from Elmo's API payloads in tests.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

ACTION_TYPES = ("new_page", "page_fix", "third_party_listing")
ACTION_STATUSES = ("draft",)
DEFAULT_STATUS = "draft"


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class Citation:
    url: str
    domain: str
    title: str | None = None
    citation_index: int = 0
    count: int = 1

    @classmethod
    def from_api(cls, raw: dict[str, Any], count: int = 1) -> "Citation":
        return cls(
            url=str(raw.get("url") or "").strip(),
            domain=str(raw.get("domain") or "").strip().lower(),
            title=(str(raw["title"]).strip() if raw.get("title") else None),
            citation_index=int(raw.get("citationIndex") or raw.get("citation_index") or 0),
            count=int(raw.get("count") or count),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RunSummary:
    id: str
    prompt_id: str
    model: str
    brand_mentioned: bool
    competitors_mentioned: list[str] = field(default_factory=list)
    citation_count: int = 0
    created_at: str | None = None
    provider: str | None = None
    web_search_enabled: bool = False
    country: str | None = None
    web_queries: list[str] = field(default_factory=list)

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> "RunSummary":
        return cls(
            id=str(raw.get("id") or ""),
            prompt_id=str(raw.get("promptId") or raw.get("prompt_id") or ""),
            model=str(raw.get("model") or ""),
            brand_mentioned=bool(raw.get("brandMentioned") or raw.get("brand_mentioned")),
            competitors_mentioned=[str(x) for x in (raw.get("competitorsMentioned") or raw.get("competitors_mentioned") or [])],
            citation_count=int(raw.get("citationCount") or raw.get("citation_count") or 0),
            created_at=raw.get("createdAt") or raw.get("created_at"),
            provider=raw.get("provider"),
            web_search_enabled=bool(raw.get("webSearchEnabled") or raw.get("web_search_enabled")),
            country=raw.get("country"),
            web_queries=[str(x) for x in (raw.get("webQueries") or raw.get("web_queries") or [])],
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class RunDetail:
    summary: RunSummary
    answer_text: str
    citations: list[Citation] = field(default_factory=list)

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> "RunDetail":
        answer = raw.get("answer") or {}
        text = answer.get("text") if isinstance(answer, dict) else None
        citations = [Citation.from_api(c) for c in (raw.get("citations") or []) if isinstance(c, dict)]
        citations = [c for c in citations if c.url]
        return cls(summary=RunSummary.from_api(raw), answer_text=str(text or ""), citations=citations)

    def to_dict(self) -> dict[str, Any]:
        return {
            "summary": self.summary.to_dict(),
            "answer_text": self.answer_text,
            "citations": [c.to_dict() for c in self.citations],
        }


@dataclass(frozen=True)
class Prompt:
    id: str
    value: str
    tags: list[str] = field(default_factory=list)
    country: str | None = None
    language: str | None = None
    enabled: bool = True

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> "Prompt":
        return cls(
            id=str(raw.get("id") or ""),
            value=str(raw.get("value") or "").strip(),
            tags=[str(x) for x in (raw.get("tags") or [])],
            country=raw.get("country"),
            language=raw.get("language"),
            enabled=bool(raw.get("enabled", True)),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PromptPerformance:
    prompt_id: str
    value: str
    tags: list[str] = field(default_factory=list)
    total_runs: int = 0
    brand_mention_rate: float = 0.0
    competitor_mention_rate: float = 0.0
    last_run_at: str | None = None

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> "PromptPerformance":
        return cls(
            prompt_id=str(raw.get("promptId") or raw.get("prompt_id") or ""),
            value=str(raw.get("value") or "").strip(),
            tags=[str(x) for x in (raw.get("tags") or [])],
            total_runs=int(raw.get("totalRuns") or raw.get("total_runs") or 0),
            brand_mention_rate=float(raw.get("brandMentionRate") or raw.get("brand_mention_rate") or 0.0),
            competitor_mention_rate=float(raw.get("competitorMentionRate") or raw.get("competitor_mention_rate") or 0.0),
            last_run_at=raw.get("lastRunAt") or raw.get("last_run_at"),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MentionEntry:
    entity: str
    count: int

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> "MentionEntry":
        return cls(entity=str(raw.get("entity") or "").strip(), count=int(raw.get("count") or 0))

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PromptSnapshot:
    prompt_id: str
    prompt_value: str
    brand_mentions_total: int
    competitor_mentions_total: int
    mentions_top: list[MentionEntry]
    citations_total: int
    brand_citations_total: int
    competitor_citations_total: int
    cited_urls_top: list[Citation]
    sentiment_score: float | None = None
    position_average: float | None = None

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> "PromptSnapshot":
        mentions = raw.get("mentions") or {}
        citations = raw.get("citations") or {}
        sentiment = raw.get("sentiment") or {}
        position = raw.get("position") or {}
        return cls(
            prompt_id=str(raw.get("promptId") or raw.get("prompt_id") or ""),
            prompt_value=str(raw.get("promptValue") or raw.get("prompt_value") or ""),
            brand_mentions_total=int(mentions.get("brandMentionsTotal") or 0),
            competitor_mentions_total=int(mentions.get("competitorMentionsTotal") or 0),
            mentions_top=[MentionEntry.from_api(x) for x in (mentions.get("mentionsTopK") or []) if isinstance(x, dict)],
            citations_total=int(citations.get("citationsTotal") or 0),
            brand_citations_total=int(citations.get("brandCitationsTotal") or 0),
            competitor_citations_total=int(citations.get("competitorCitationsTotal") or 0),
            cited_urls_top=[Citation.from_api(x) for x in (citations.get("citedUrlsTopK") or []) if isinstance(x, dict)],
            sentiment_score=(float(sentiment["score"]) if sentiment.get("score") is not None else None),
            position_average=(float(position["average"]) if position.get("average") is not None else None),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class PageSnapshot:
    url: str
    final_url: str
    status_code: int
    title: str = ""
    meta_description: str = ""
    markdown: str = ""
    headings: list[str] = field(default_factory=list)
    word_count: int = 0
    fetched_at: str = field(default_factory=utc_now_iso)
    crawler: str = "crawl4ai"
    error: str | None = None
    robots_allowed: bool = True
    robots_reason: str = ""

    @property
    def ok(self) -> bool:
        # Crawl4AI can return a 3xx status with the final page content when the
        # URL is a canonical redirect (for example www -> apex). Treat a
        # content-bearing 2xx/3xx as usable evidence; never treat 4xx/5xx as ok.
        return 200 <= self.status_code < 400 and not self.error and bool(self.markdown.strip())

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "PageSnapshot":
        fields = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in raw.items() if k in fields})


@dataclass
class Evidence:
    url: str
    title: str
    citation_count: int
    quote: str
    has: str
    we_lack: str
    status_code: int = 200
    domain: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Evidence":
        fields = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in raw.items() if k in fields})


@dataclass
class Action:
    id: str
    rank: int
    score: float
    prompt_id: str
    prompt: str
    type: str
    target_url: str
    evidence: list[Evidence]
    diagnosis: str
    draft: str
    status: str = DEFAULT_STATUS
    brands: list[str] = field(default_factory=list)
    source_run_ids: list[str] = field(default_factory=list)
    cited_urls: list[Citation] = field(default_factory=list)
    confidence: float = 0.0
    created_at: str = field(default_factory=utc_now_iso)
    title: str = ""

    @property
    def evidence_url(self) -> str:
        return self.evidence[0].url if self.evidence else ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "rank": self.rank,
            "score": self.score,
            "title": self.title,
            "prompt_id": self.prompt_id,
            "prompt": self.prompt,
            "type": self.type,
            "target_url": self.target_url,
            "evidence": [e.to_dict() for e in self.evidence],
            "evidence_url": self.evidence_url,
            "diagnosis": self.diagnosis,
            "draft": self.draft,
            "status": self.status,
            "brands": self.brands,
            "source_run_ids": self.source_run_ids,
            "cited_urls": [c.to_dict() for c in self.cited_urls],
            "confidence": self.confidence,
            "created_at": self.created_at,
        }


@dataclass
class SkipRecord:
    prompt_id: str
    prompt: str
    reason: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AnalysisResult:
    run_id: str
    generated_at: str
    window_start: str
    window_end: str
    brand_id: str
    brand_name: str
    actions: list[Action] = field(default_factory=list)
    skipped: list[SkipRecord] = field(default_factory=list)
    crawl_errors: list[dict[str, Any]] = field(default_factory=list)
    spend: dict[str, Any] = field(default_factory=dict)
    stats: dict[str, Any] = field(default_factory=dict)
    limitations: list[str] = field(default_factory=list)
    model: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "run_id": self.run_id,
            "generated_at": self.generated_at,
            "window": {"start": self.window_start, "end": self.window_end},
            "brand": {"id": self.brand_id, "name": self.brand_name},
            "model": self.model,
            "spend": self.spend,
            "stats": self.stats,
            "limitations": self.limitations,
            "actions": [a.to_dict() for a in self.actions],
            "skipped": [s.to_dict() for s in self.skipped],
            "crawl_errors": self.crawl_errors,
        }
