"""The Phase 2 analysis pipeline.

The pipeline is intentionally evidence-first:

1. Read prompts and prompt performance from Elmo.
2. Keep prompts where RelatiV has zero mentions and total runs > 0.
3. Re-check mentions locally across sampled answers.
4. Read the prompt snapshot's brands and cited URLs.
5. Crawl cited pages (robots-aware) and RelatiV pages.
6. Ask DeepSeek for one diagnosis + draft with verbatim evidence.
7. Reject any evidence URL/quote that cannot be matched to a crawled page.
8. Rank and write draft-only actions.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
import secrets
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable, Protocol
from urllib.parse import urlparse

import httpx

from .actions import (
    ActionValidationError,
    stable_action_id,
    validate_actions,
    write_run_artifacts,
)
from .budget import BudgetGuard, BudgetUnavailable, SpendCapReached, budget_summary
from .citations import normalize_url, same_domain, top_citations
from .config import Settings
from .elmo import ElmoClient, analysis_window
from .llm import DraftResult, LLMError, LLMClient, safe_fallback_draft, unsupported_claims
from .mentions import (
    all_subjects,
    brand_subject,
    detect_mentions,
    is_mentioned,
)
from .models import (
    ACTION_TYPES,
    Action,
    AnalysisResult,
    Citation,
    Evidence,
    PageSnapshot,
    Prompt,
    PromptPerformance,
    PromptSnapshot,
    RunDetail,
    RunSummary,
    SkipRecord,
    utc_now_iso,
)
from .report import render_report, render_stdout_summary


class AnalyserError(RuntimeError):
    pass


class CrawlerLike(Protocol):
    async def crawl_many(self, urls: Iterable[str], concurrency: int = 3) -> dict[str, PageSnapshot]:
        ...


class LLMLike(Protocol):
    async def tag_brands(self, prompt: str, answer_excerpts: Iterable[str], max_tokens: int = 1200, temperature: float = 0.1) -> list[str]:
        ...

    async def diagnose_and_draft(
        self,
        prompt: str,
        brands: Iterable[str],
        evidence_pages: Iterable[PageSnapshot],
        brand_pages: Iterable[PageSnapshot],
        max_tokens: int = 4096,
        temperature: float = 0.2,
    ) -> DraftResult:
        ...


STOPWORDS = {
    "a", "an", "and", "are", "as", "at", "be", "best", "by", "can", "do", "does", "for", "from",
    "how", "i", "in", "is", "it", "its", "me", "my", "of", "on", "or", "our", "so", "that", "the",
    "their", "them", "there", "these", "they", "this", "to", "was", "we", "what", "when", "where",
    "which", "who", "why", "will", "with", "you", "your", "using", "use", "tool", "tools", "ai",
    "video", "videos", "clip", "clips", "clipping", "software", "platform", "app", "make", "get",
    "need", "want", "like", "about", "into", "than", "then", "also", "just", "not", "no", "yes",
}
NUMBER_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
SLUG_RE = re.compile(r"[^a-z0-9]+")


def _tokens(*values: str) -> list[str]:
    words: list[str] = []
    for value in values:
        for word in re.findall(r"[a-z0-9]+", (value or "").lower()):
            if len(word) > 2 and word not in STOPWORDS and word not in words:
                words.append(word)
    return words


def _slugify(text: str, max_words: int = 6) -> str:
    words = _tokens(text)[:max_words]
    slug = "-".join(words)
    return slug or "aeo-gap"


def _short_hash(text: str, length: int = 5) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:length]


def _normalize_quote(text: str) -> str:
    text = text or ""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"^\s{0,3}#{1,6}\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s{0,3}>\s?", "", text, flags=re.MULTILINE)
    text = re.sub(r"^\s{0,3}[-+*]\s+", "", text, flags=re.MULTILINE)
    text = re.sub(r"[*_`~]+", "", text)
    return re.sub(r"\s+", " ", text).strip().lower()


def _quote_in_page(quote: str, markdown: str) -> bool:
    normalized_quote = _normalize_quote(quote)
    if len(normalized_quote) < 20:
        return False
    page = _normalize_quote(markdown)
    if normalized_quote in page:
        return True
    # Accept a quoted excerpt with an ellipsis if every substantial segment is present.
    if "..." in quote or "…" in quote:
        segments = [seg.strip() for seg in re.split(r"\.\.\.|…", quote) if len(_normalize_quote(seg)) >= 20]
        return bool(segments) and all(_normalize_quote(seg) in page for seg in segments)
    return False


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def _dedupe_names(values: Iterable[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for value in values:
        name = re.sub(r"\s+", " ", str(value or "")).strip()
        if len(name) < 2 or len(name) > 80:
            continue
        key = name.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(name)
    return out


def _canonical_brand_names(values: Iterable[str], subjects: Iterable[object]) -> list[str]:
    """Merge aliases such as OpusClip/Vizard.ai into the tracked display name."""
    lookup: dict[str, str] = {}
    for subject in subjects:
        name = str(getattr(subject, "name", "") or "").strip()
        if not name:
            continue
        lookup[name.lower()] = name
        for alias in getattr(subject, "aliases", ()) or ():
            alias = str(alias or "").strip().lower()
            if alias:
                lookup[alias] = name
        for domain in getattr(subject, "domains", ()) or ():
            domain = str(domain or "").strip().lower().removeprefix("www.")
            if domain:
                lookup[domain] = name
    out: list[str] = []
    seen: set[str] = set()
    for raw in values:
        name = re.sub(r"\s+", " ", str(raw or "")).strip()
        if len(name) < 2 or len(name) > 80:
            continue
        canonical = lookup.get(name.lower(), name)
        key = canonical.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(canonical)
    return out


@dataclass
class AnalysisOptions:
    limit_prompts: int | None = None
    prompt_ids: set[str] | None = None
    dry_run: bool = False
    no_llm: bool = False
    ignore_off_peak: bool = False


class GapAnalyser:
    def __init__(
        self,
        settings: Settings,
        elmo: ElmoClient,
        crawler: CrawlerLike,
        llm: LLMLike,
        budget: BudgetGuard,
        http_client: httpx.AsyncClient | None = None,
        now: datetime | None = None,
        run_id: str | None = None,
    ) -> None:
        self.settings = settings
        self.elmo = elmo
        self.crawler = crawler
        self.llm = llm
        self.budget = budget
        self._client = http_client
        self._owns_client = http_client is None
        self.now = now or datetime.now(timezone.utc)
        self.run_id = run_id or settings.run_id or (
            self.now.strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(2)
        )
        self.brand = brand_subject(settings)
        self.subjects = all_subjects(settings)
        self._brand_page_cache: list[PageSnapshot] = []
        self._crawl_ok_urls: set[str] = set()

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=30.0, follow_redirects=True)
        return self._client

    async def run(self, options: AnalysisOptions | None = None) -> AnalysisResult:
        options = options or AnalysisOptions()
        self.settings.ensure_dirs()
        start, end = analysis_window(self.settings.window_days, self.now)

        if options.dry_run:
            return await self._dry_run(start, end, options)

        prompts = await self.elmo.list_prompts()
        performance = {
            row.prompt_id: row
            for row in await self.elmo.prompt_performance(start, end)
        }
        prompts = [p for p in prompts if p.enabled and p.value]
        prompts_with_runs = [p for p in prompts if (performance.get(p.id) and performance[p.id].total_runs > 0)]
        missing = [
            p
            for p in prompts_with_runs
            if performance[p.id].brand_mention_rate < 1e-9
        ]
        missing.sort(key=lambda p: p.value.lower())
        if options.prompt_ids:
            missing = [p for p in missing if p.id in options.prompt_ids]
        effective_limit = options.limit_prompts if options.limit_prompts is not None else self.settings.max_prompts
        missing = missing[: max(0, effective_limit)]

        brand_pages = await self._load_brand_pages(missing)
        for page in brand_pages:
            if page.ok:
                self._crawl_ok_urls.add(page.url)
                if page.final_url:
                    self._crawl_ok_urls.add(page.final_url)
        if not any(p.ok for p in brand_pages):
            # No RelatiV page means there is nothing to compare against.
            result = self._empty_result(
                start,
                end,
                options,
                reason="RelatiV site could not be crawled; refusing to produce unevidenced actions.",
            )
            await self._write(result)
            return result

        actions: list[Action] = []
        skipped: list[SkipRecord] = []
        crawl_errors: list[dict[str, Any]] = []
        stats: dict[str, Any] = {
            "prompts_total": len(prompts),
            "prompts_with_runs": len(prompts_with_runs),
            "missing_prompts": len(missing),
            "analyzed_prompts": 0,
            "crawl_attempts": 0,
            "crawl_ok": 0,
            "robots_blocked": 0,
            "actions_by_type": {},
        }
        llm_failures = 0
        stopped_reason = ""

        for index, prompt in enumerate(missing, start=1):
            if options.no_llm:
                skipped.append(SkipRecord(prompt.id, prompt.value, "no_llm", "LLM use disabled by --no-llm"))
                continue
            try:
                outcome = await self._analyse_prompt(prompt, start, end)
            except SpendCapReached as exc:
                stopped_reason = f"spend_cap_reached: {exc}"
                skipped.append(SkipRecord(prompt.id, prompt.value, "spend_cap_reached", str(exc)))
                break
            except BudgetUnavailable as exc:
                stopped_reason = f"budget_unavailable: {exc}"
                skipped.append(SkipRecord(prompt.id, prompt.value, "budget_unavailable", str(exc)))
                break
            except (LLMError, ActionValidationError) as exc:
                llm_failures += 1
                skipped.append(SkipRecord(prompt.id, prompt.value, "llm_or_validation_error", str(exc)[:300]))
                if llm_failures >= 3:
                    stopped_reason = "three consecutive LLM/validation failures"
                    break
                continue
            except Exception as exc:  # keep one bad prompt from killing the run
                skipped.append(SkipRecord(prompt.id, prompt.value, "analysis_error", f"{type(exc).__name__}: {exc}"[:300]))
                continue

            stats["analyzed_prompts"] += 1
            if outcome.action is not None:
                actions.append(outcome.action)
                stats.setdefault("actions_by_type", {})
                stats["actions_by_type"][outcome.action.type] = stats["actions_by_type"].get(outcome.action.type, 0) + 1
            if outcome.skip is not None:
                skipped.append(outcome.skip)
            for page in outcome.pages:
                stats["crawl_attempts"] += 1
                self._crawl_ok_urls.add(page.url)
                if page.final_url:
                    self._crawl_ok_urls.add(page.final_url)
                if page.ok:
                    stats["crawl_ok"] += 1
                elif not page.robots_allowed:
                    stats["robots_blocked"] += 1
                    crawl_errors.append({"url": page.url, "reason": page.robots_reason or page.error or "robots blocked"})
                elif page.error:
                    crawl_errors.append({"url": page.url, "reason": page.error})
            if index % 5 == 0:
                print(f"[gap] analysed {index}/{len(missing)} prompts, {len(actions)} actions, {len(skipped)} skipped", flush=True)

        self._rank(actions)
        try:
            final_budget = await self.budget.refresh(force=True)
        except Exception:
            final_budget = None
        spend = budget_summary(final_budget)
        if stopped_reason:
            stats["stopped_reason"] = stopped_reason

        stats["unique_evidence_urls"] = len({e.url for a in actions for e in a.evidence})
        stats["actions"] = len(actions)
        stats["skipped"] = len(skipped)
        limitations = list(self.settings.limitations)
        if not any(a.type == "third_party_listing" for a in actions):
            limitations.append(
                "No third-party listing/outreach action was produced because the sampled cited URLs were "
                "owned by RelatiV or a tracked competitor, not by a list, directory, or community thread."
            )
        if stopped_reason:
            limitations.append(f"The run stopped early: {stopped_reason}. Remaining prompts were not analysed.")
        if any(s.reason == "evidence_rejected" for s in skipped):
            limitations.append(
                "Some model-proposed evidence was rejected because its URL or quote could not be matched "
                "to a successfully crawled page."
            )

        result = AnalysisResult(
            run_id=self.run_id,
            generated_at=self.now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            window_start=start.isoformat().replace("+00:00", "Z"),
            window_end=end.isoformat().replace("+00:00", "Z"),
            brand_id=self.settings.brand_id,
            brand_name=self.settings.brand_name,
            actions=actions,
            skipped=skipped,
            crawl_errors=crawl_errors,
            spend=spend,
            stats=stats,
            limitations=limitations,
            model=self.settings.diagnosis_model,
        )
        if actions:
            validate_actions(result, crawled_urls=self._crawl_ok_urls)
        await self._write(result)
        print(render_stdout_summary(result), flush=True)
        return result

    async def _analyse_prompt(self, prompt: Prompt, start: datetime, end: datetime) -> "_PromptOutcome":
        snapshot = await self.elmo.snapshot(prompt.id, start, end, k_mentions=10, k_citations=20)
        if snapshot.brand_mentions_total > 0:
            return _PromptOutcome(
                skip=SkipRecord(prompt.id, prompt.value, "elmo_mention_detected", f"Elmo reports {snapshot.brand_mentions_total} brand mentions"),
                pages=[],
            )

        runs = await self.elmo.list_runs(prompt.id, start, end, limit=10, max_pages=1)
        candidates = [r for r in runs if r.citation_count > 0][:3] or runs[:3]
        details: list[RunDetail] = []
        for run in candidates:
            try:
                details.append(await self.elmo.get_run(prompt.id, run.id))
            except Exception:
                continue

        for detail in details:
            if detail.summary.brand_mentioned or is_mentioned(detail.answer_text, self.brand):
                return _PromptOutcome(
                    skip=SkipRecord(
                        prompt.id,
                        prompt.value,
                        "local_mention_detected",
                        f"RelatiV was found in run {detail.summary.id} despite the baseline flag",
                    ),
                    pages=[],
                )

        if snapshot.brand_citations_total > 0:
            return _PromptOutcome(
                skip=SkipRecord(
                    prompt.id,
                    prompt.value,
                    "brand_cited_without_mention",
                    "RelatiV's domain was cited but the brand was not mentioned; this is a branding/citation issue, not a missing-page gap.",
                ),
                pages=[],
            )

        tracked_brands = [m.entity for m in snapshot.mentions_top if m.entity]
        tracked_brands.extend(name for run in runs for name in run.competitors_mentioned if name)
        brands = _canonical_brand_names(tracked_brands, self.subjects)
        if not brands and details:
            try:
                brands = _canonical_brand_names(
                    await self.llm.tag_brands(
                        prompt.value,
                        [d.answer_text[:5000] for d in details],
                        max_tokens=self.settings.tagging_max_tokens,
                        temperature=0.1,
                    ),
                    self.subjects,
                )
            except (SpendCapReached, BudgetUnavailable):
                raise
            except Exception:
                brands = []
        elif details:
            # Add untracked brands to the tracked list without losing the tracked ones.
            try:
                extra = await self.llm.tag_brands(
                    prompt.value,
                    [d.answer_text[:5000] for d in details],
                    max_tokens=self.settings.tagging_max_tokens,
                    temperature=0.1,
                )
                brands = _canonical_brand_names([*brands, *extra], self.subjects)
            except (SpendCapReached, BudgetUnavailable):
                raise
            except Exception:
                pass

        citations = top_citations(
            snapshot.cited_urls_top,
            limit=self.settings.max_urls_per_prompt,
            exclude_domains=self.settings.brand_domains,
        )
        if not citations:
            return _PromptOutcome(
                skip=SkipRecord(prompt.id, prompt.value, "no_citations", "Elmo snapshot has no cited URLs outside RelatiV's domains"),
                pages=[],
            )

        pages_map = await self.crawler.crawl_many([c.url for c in citations], concurrency=self.settings.crawl_concurrency)
        pages = list(pages_map.values())
        usable = [p for p in pages if p.ok]
        if not usable:
            return _PromptOutcome(
                skip=SkipRecord(prompt.id, prompt.value, "no_crawlable_evidence", "Every cited URL was blocked, failed, or empty"),
                pages=pages,
            )

        citation_by_url = {c.url: c for c in citations}
        brand_pages = self._best_brand_pages(prompt)
        draft = await self.llm.diagnose_and_draft(
            prompt.value,
            brands,
            usable,
            brand_pages,
            max_tokens=self.settings.diagnosis_max_tokens,
            temperature=self.settings.temperature,
        )
        action, skip = self._build_action(
            prompt,
            draft,
            pages,
            citation_by_url,
            brand_pages,
            brands=brands,
            source_run_ids=[d.summary.id for d in details],
            cited_urls=citations,
        )
        return _PromptOutcome(action=action, skip=skip, pages=pages)

    def _build_action(
        self,
        prompt: Prompt,
        draft: DraftResult,
        pages: list[PageSnapshot],
        citation_by_url: dict[str, Citation],
        brand_pages: list[PageSnapshot],
        brands: list[str] | None = None,
        source_run_ids: list[str] | None = None,
        cited_urls: list[Citation] | None = None,
    ) -> tuple[Action | None, SkipRecord | None]:
        page_by_url: dict[str, PageSnapshot] = {}
        for page in pages:
            if page.url:
                page_by_url[normalize_url(page.url) or page.url] = page
            if page.final_url:
                page_by_url[normalize_url(page.final_url) or page.final_url] = page

        evidence: list[Evidence] = []
        for item in draft.evidence:
            raw_url = normalize_url(item.get("url", ""))
            if not raw_url:
                continue
            page = page_by_url.get(raw_url)
            if page is None or not page.ok:
                continue
            quote = item.get("quote", "").strip()
            if len(quote) < 20:
                continue
            if not _quote_in_page(quote, page.markdown):
                continue
            if not item.get("has", "").strip() or not item.get("we_lack", "").strip():
                continue
            citation = citation_by_url.get(page.url) or citation_by_url.get(raw_url)
            evidence.append(
                Evidence(
                    url=page.url,
                    title=page.title or (citation.title if citation else page.url),
                    citation_count=citation.count if citation else 1,
                    quote=quote,
                    has=item["has"].strip(),
                    we_lack=item["we_lack"].strip(),
                    status_code=page.status_code,
                    domain=urlparse(page.url).netloc.removeprefix("www."),
                )
            )
        if not evidence:
            return None, SkipRecord(
                prompt.id,
                prompt.value,
                "evidence_rejected",
                "The model proposed no evidence URL and verbatim quote that matched a crawled page.",
            )

        action_type = draft.action_type if draft.action_type in ACTION_TYPES else "new_page"
        target_url = self._resolve_target(prompt, action_type, draft.target_url, evidence, brand_pages)
        action_type = self._classify_action(prompt, target_url, evidence, brand_pages, action_type)
        target_url = self._resolve_target(prompt, action_type, target_url, evidence, brand_pages)

        facts_corpus = "\n\n".join(p.markdown for p in [*brand_pages, *pages] if p.ok)
        draft_text = draft.draft.strip()
        bad_claims = unsupported_claims(draft_text, facts_corpus) if draft_text else []
        if not draft_text or bad_claims:
            draft_text = safe_fallback_draft(action_type, prompt.value, [e.to_dict() for e in evidence], brand_pages)
        diagnosis = draft.diagnosis.strip() or (
            f"{prompt.value} is answered by pages that RelatiV does not match closely enough. "
            f"The cited evidence is attached for a human editor to review."
        )
        title = draft.title.strip() or prompt.value.strip().rstrip("?")
        confidence = _clamp(float(draft.confidence or 0.0), 0.0, 1.0)
        action = Action(
            id=stable_action_id(prompt.id, action_type, target_url),
            rank=0,
            score=0.0,
            prompt_id=prompt.id,
            prompt=prompt.value,
            type=action_type,
            target_url=target_url,
            evidence=evidence,
            diagnosis=diagnosis,
            draft=draft_text,
            status="draft",
            brands=brands or [],
            source_run_ids=source_run_ids or [],
            cited_urls=cited_urls or [],
            confidence=confidence,
            created_at=utc_now_iso(),
            title=title,
        )
        return action, None

    def _resolve_target(
        self,
        prompt: Prompt,
        action_type: str,
        proposed: str,
        evidence: list[Evidence],
        brand_pages: list[PageSnapshot],
    ) -> str:
        if action_type == "third_party_listing":
            for item in evidence:
                if not same_domain(item.url, self.settings.brand_domains) and not self._is_competitor_url(item.url):
                    return item.url
            action_type = "page_fix"
        if action_type == "page_fix":
            normalized = normalize_url(proposed or "")
            for page in brand_pages:
                if page.ok and normalized and normalize_url(page.url) == normalized:
                    return page.url
            best = self._best_brand_pages(prompt)
            if best:
                return best[0].url
            action_type = "new_page"
        if action_type == "new_page":
            normalized = normalize_url(proposed or "")
            if normalized and same_domain(normalized, self.settings.brand_domains):
                return normalized
            return self._proposed_new_url(prompt)
        return proposed or self._proposed_new_url(prompt)

    def _classify_action(
        self,
        prompt: Prompt,
        target_url: str,
        evidence: list[Evidence],
        brand_pages: list[PageSnapshot],
        proposed_type: str,
    ) -> str:
        if proposed_type == "third_party_listing":
            if any(
                not same_domain(e.url, self.settings.brand_domains) and not self._is_competitor_url(e.url)
                for e in evidence
            ):
                return "third_party_listing"
        if target_url and same_domain(target_url, self.settings.brand_domains):
            if any(page.ok and normalize_url(page.url) == normalize_url(target_url) for page in brand_pages):
                return "page_fix"
            return "new_page"
        if proposed_type in ACTION_TYPES:
            return proposed_type
        return "new_page"

    def _proposed_new_url(self, prompt: Prompt) -> str:
        base = self.settings.base_site.rstrip("/")
        text = prompt.value.lower()
        for competitor in self.settings.competitors:
            name = str(competitor.get("name") or "").lower()
            if name and name in text and ("alternative" in text or "instead of" in text):
                return f"{base}/alternatives/{_slugify(name, 3)}"
        if " vs " in f" {text} " or "compare" in text:
            return f"{base}/comparisons/{_slugify(prompt.value, 5)}-{_short_hash(prompt.id, 4)}"
        if any(word in text for word in ("pricing", "price", "cost", "how much")):
            return f"{base}/pricing/{_slugify(prompt.value, 5)}-{_short_hash(prompt.id, 4)}"
        return f"{base}/blog/{_slugify(prompt.value, 6)}-{_short_hash(prompt.id, 4)}"

    def _is_competitor_url(self, url: str) -> bool:
        for competitor in self.settings.competitors:
            if same_domain(url, competitor.get("domains") or []):
                return True
        return False

    def _best_brand_pages(self, prompt: Prompt) -> list[PageSnapshot]:
        if not self._brand_page_cache:
            return []
        tag_text = " ".join([prompt.value, *prompt.tags])
        prompt_tokens = set(_tokens(prompt.value, *prompt.tags))
        scored: list[tuple[float, PageSnapshot]] = []
        for page in self._brand_page_cache:
            if not page.ok:
                continue
            haystack = " ".join([page.url, page.title, page.meta_description, *page.headings]).lower()
            score = sum(3.0 if token in page.url.lower() else 1.0 for token in prompt_tokens if token in haystack)
            if "pricing" in prompt_tokens and "/plans" in page.url:
                score += 6
            if "podcast" in tag_text and "podcasters" in page.url:
                score += 6
            if "stream" in tag_text and "livestreamers" in page.url:
                score += 6
            if "agenc" in tag_text and "/agencies" in page.url:
                score += 6
            if "youtube" in tag_text and "youtube-shorts-maker" in page.url:
                score += 5
            if "taste" in tag_text and "creator-taste" in page.url:
                score += 5
            if ("opus" in tag_text or "alternative" in tag_text) and "vs-opusclip" in page.url:
                score += 4
            scored.append((score, page))
        scored.sort(key=lambda pair: (-pair[0], pair[1].url))
        top = [page for _, page in scored[:3]]
        homepage = next((p for p in self._brand_page_cache if p.ok and urlparse(p.url).path in {"", "/"}), None)
        if homepage and homepage not in top:
            top = [*top, homepage][:3]
        return top

    async def _load_brand_pages(self, prompts: list[Prompt]) -> list[PageSnapshot]:
        urls = await self._brand_sitemap_urls()
        chosen = self._select_brand_urls(urls, prompts, self.settings.max_brand_pages)
        pages_map = await self.crawler.crawl_many(chosen, concurrency=self.settings.crawl_concurrency)
        self._brand_page_cache = list(pages_map.values())
        return self._brand_page_cache

    async def _brand_sitemap_urls(self) -> list[str]:
        urls: list[str] = []
        client = await self._get_client()
        try:
            response = await client.get(
                self.settings.sitemap_url,
                headers={"User-Agent": self.settings.user_agent, "Accept": "application/xml,text/xml,*/*"},
            )
            if response.status_code == 200 and response.text.strip():
                urls = self._parse_sitemap(response.text, self.settings.sitemap_url)
        except (httpx.HTTPError, ValueError):
            urls = []
        if not urls:
            urls = self._seed_brand_urls()
        return urls

    def _parse_sitemap(self, text: str, base_url: str) -> list[str]:
        urls: list[str] = []
        try:
            root = ET.fromstring(text)
        except ET.ParseError:
            return []
        ns = ""
        if root.tag.startswith("{"):
            ns = root.tag.split("}", 1)[0] + "}"
        for loc in root.findall(f".//{ns}loc"):
            value = (loc.text or "").strip()
            if value:
                urls.append(value)
        return [u for u in urls if same_domain(u, self.settings.brand_domains)]

    def _seed_brand_urls(self) -> list[str]:
        base = self.settings.base_site.rstrip("/")
        return [
            base,
            f"{base}/plans",
            f"{base}/use-cases",
            f"{base}/use-cases/podcasters",
            f"{base}/use-cases/livestreamers",
            f"{base}/use-cases/agencies",
            f"{base}/features/creator-taste",
            f"{base}/tools/youtube-shorts-maker",
            f"{base}/blog",
        ]

    def _select_brand_urls(self, urls: Iterable[str], prompts: list[Prompt], limit: int) -> list[str]:
        all_urls = list(dict.fromkeys([*urls, *self._seed_brand_urls()]))
        tag_text = " ".join([p.value + " " + " ".join(p.tags) for p in prompts]).lower()
        scored: list[tuple[float, str]] = []
        for url in all_urls:
            path = urlparse(url).path.lower()
            if any(part in path for part in ("/demos/", "/privacy", "/terms", "/login", "/dashboard", "/api", "/checkout")):
                continue
            score = 0.0
            if path in {"", "/"}:
                score += 20
            if "/plans" in path:
                score += 10
            if "podcast" in tag_text and "podcasters" in path:
                score += 10
            if "stream" in tag_text and "livestreamers" in path:
                score += 10
            if "agenc" in tag_text and "/agencies" in path:
                score += 10
            if "youtube" in tag_text and "youtube-shorts-maker" in path:
                score += 8
            if "taste" in tag_text and "creator-taste" in path:
                score += 8
            if ("opus" in tag_text or "alternative" in tag_text) and "vs-opusclip" in path:
                score += 7
            if "comparison" in tag_text and "/blog/relativ-vs-" in path:
                score += 6
            for token in set(_tokens(tag_text)):
                if token in path:
                    score += 1
            scored.append((score, url))
        scored.sort(key=lambda pair: (-pair[0], pair[1]))
        chosen: list[str] = []
        for _, url in scored:
            if url not in chosen:
                chosen.append(url)
            if len(chosen) >= limit:
                break
        return chosen

    async def _dry_run(self, start: datetime, end: datetime, options: AnalysisOptions) -> AnalysisResult:
        prompts = await self.elmo.list_prompts()
        performance = {row.prompt_id: row for row in await self.elmo.prompt_performance(start, end)}
        missing = [p for p in prompts if performance.get(p.id) and performance[p.id].total_runs > 0 and performance[p.id].brand_mention_rate < 1e-9]
        print(f"[gap] dry-run: {len(prompts)} prompts, {len(missing)} missing RelatiV, no crawl/LLM calls", flush=True)
        for prompt in missing[: options.limit_prompts or len(missing)]:
            snapshot = await self.elmo.snapshot(prompt.id, start, end, k_mentions=10, k_citations=20)
            print(
                f"[gap] {prompt.value[:95]}\n"
                f"      brands: {', '.join(m.entity for m in snapshot.mentions_top) or '(none)'}\n"
                f"      cited: {', '.join(c.url for c in snapshot.cited_urls_top[:5]) or '(none)'}",
                flush=True,
            )
        return AnalysisResult(
            run_id=self.run_id,
            generated_at=self.now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            window_start=start.isoformat().replace("+00:00", "Z"),
            window_end=end.isoformat().replace("+00:00", "Z"),
            brand_id=self.settings.brand_id,
            brand_name=self.settings.brand_name,
            stats={"dry_run": True, "prompts_total": len(prompts), "missing_prompts": len(missing)},
            limitations=list(self.settings.limitations),
            model=self.settings.diagnosis_model,
        )

    def _empty_result(self, start: datetime, end: datetime, options: AnalysisOptions, reason: str) -> AnalysisResult:
        return AnalysisResult(
            run_id=self.run_id,
            generated_at=self.now.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            window_start=start.isoformat().replace("+00:00", "Z"),
            window_end=end.isoformat().replace("+00:00", "Z"),
            brand_id=self.settings.brand_id,
            brand_name=self.settings.brand_name,
            skipped=[SkipRecord("", "", "no_brand_pages", reason)],
            stats={"stopped_reason": reason},
            limitations=list(self.settings.limitations) + [reason],
            model=self.settings.diagnosis_model,
        )

    async def _write(self, result: AnalysisResult) -> dict[str, Any]:
        report = render_report(result)
        evidence_payload = {
            "run_id": result.run_id,
            "generated_at": result.generated_at,
            "actions": {
                action.id: [e.to_dict() for e in action.evidence]
                for action in result.actions
            },
            "crawl_errors": result.crawl_errors,
        }
        paths = write_run_artifacts(self.settings.output_dir, result, report, evidence_payload)
        print(f"[gap] wrote {paths['actions']} and {paths['report']}", flush=True)
        return paths

    def _rank(self, actions: list[Action]) -> None:
        for action in actions:
            citations = sum(e.citation_count for e in action.evidence)
            type_weight = {"page_fix": 22.0, "new_page": 25.0, "third_party_listing": 15.0}.get(action.type, 10.0)
            prompt_bonus = 6.0 if "alternative" in action.prompt.lower() or " vs " in f" {action.prompt.lower()} " else 0.0
            action.score = round(
                30.0 * math.log1p(max(0, citations))
                + 8.0 * len(action.brands)
                + 8.0 * len(action.evidence)
                + type_weight
                + 18.0 * action.confidence
                + prompt_bonus,
                2,
            )
        actions.sort(key=lambda a: (-a.score, a.prompt_id, a.id))
        for rank, action in enumerate(actions, start=1):
            action.rank = rank


@dataclass
class _PromptOutcome:
    action: Action | None = None
    skip: SkipRecord | None = None
    pages: list[PageSnapshot] = field(default_factory=list)


