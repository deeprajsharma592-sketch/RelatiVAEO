"""DeepSeek calls through the local OpenAI-Responses gateway.

Phase 2 uses DeepSeek V4.1 Flash for entity tagging, diagnosis, and drafts. It
does not use the Ollama Phi model. Every call is checked against the spend guard
first and is asked for structured JSON.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from typing import Any, Iterable

import httpx

from .budget import BudgetGuard, BudgetUnavailable, SpendCapReached
from .models import PageSnapshot


class LLMError(RuntimeError):
    pass


class LLMJSONError(LLMError):
    pass


TAGGING_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "brands": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "evidence": {"type": "string"},
                },
                "required": ["name", "evidence"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["brands"],
    "additionalProperties": False,
}

DIAGNOSIS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "action_type": {"type": "string", "enum": ["new_page", "page_fix", "third_party_listing"]},
        "target_url": {"type": "string"},
        "title": {"type": "string"},
        "diagnosis": {"type": "string"},
        "evidence": {
            "type": "array",
            "minItems": 1,
            "items": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "quote": {"type": "string"},
                    "has": {"type": "string"},
                    "we_lack": {"type": "string"},
                },
                "required": ["url", "quote", "has", "we_lack"],
                "additionalProperties": False,
            },
        },
        "draft": {"type": "string"},
        "confidence": {"type": "number"},
    },
    "required": ["action_type", "target_url", "title", "diagnosis", "evidence", "draft", "confidence"],
    "additionalProperties": False,
}

TAGGING_SYSTEM = """You extract company and product names from AI answer text for an Answer Engine Optimization analysis.

Rules:
- Return only names that are explicitly present in the text.
- Include AI video clipping tools, editing tools, platforms, and agencies.
- Exclude generic words and formats: AI, artificial intelligence, YouTube, TikTok, Instagram, Reels, Shorts, podcast, video, clips, creator, editor, app, software, tool, platform, API, free plan, subscription, watermark, caption.
- Exclude the reader's brand unless it is explicitly named: RelatiV, RelatiV Clips, relativclips.com.
- Preserve the name as written; do not merge different products.
- For each name, include a short exact phrase from the text as evidence.
- If no brand or product name is present, return {"brands": []}.

Return JSON only, matching the provided schema. Do not add commentary."""

DIAGNOSIS_SYSTEM = """You are an AEO/GEO content gap analyst for RelatiV (relativclips.com), an AI video clipper that turns long videos and YouTube links into captioned vertical clips for TikTok, Reels and Shorts.

You will receive:
1. A buyer prompt where RelatiV was not mentioned.
2. Brands mentioned in the AI answers.
3. Cited pages that were crawled successfully, with exact excerpts.
4. RelatiV pages, with exact excerpts and facts.
5. The action types you may choose.

Task: choose exactly one action and write a draft a human can review. The action must be justified by at least one cited page that was crawled. Use only the supplied evidence and facts. Never invent a feature, customer count, rating, award, review, price, partnership, or performance claim. If the supplied facts do not support a claim, omit it.

Action types:
- new_page: RelatiV has no existing page that can reasonably answer this prompt. Propose a new URL on https://www.relativclips.com and write a content brief with H1, meta description, sections, FAQ, internal links, and JSON-LD suggestions.
- page_fix: an existing RelatiV page is relevant but is missing an answer, section, proof point, comparison, FAQ, or schema that the cited page has. Give the exact page URL and specific edits.
- third_party_listing: the cited page is a third-party list, directory, review, community thread, or comparison where RelatiV is absent. Draft a factual listing or outreach request. The target_url is the third-party page.

Evidence rules:
- Every evidence item's url must be one of the cited page URLs supplied.
- The quote must be copied verbatim from that page's excerpt.
- `has` says what the cited page contains.
- `we_lack` says what RelatiV's page lacks, or why no RelatiV page covers it.
- No evidence, no action. Do not use a URL that was not crawled.

Draft rules:
- Markdown. No placeholders like [insert]. No fake reviews, testimonials, or bot-posting instructions.
- Do not claim RelatiV is "the best", "most popular", or "trusted by N users" unless a supplied fact says so.
- Prefer evergreen list prices. If a RelatiV page shows both a struck-through standard price and a time-bound sale price, use the standard price in the diagnosis and draft, and mention the sale only as time-bound if at all.
- For new_page/page_fix, write a practical content brief that a writer can execute.
- For third_party_listing, write a short, polite outreach email with a factual RelatiV blurb and one clear ask. Nothing is sent automatically.

Return JSON only, matching the provided schema. Do not add commentary."""


def _extract_output_text(payload: dict[str, Any]) -> str:
    output = payload.get("output") or []
    parts: list[str] = []
    for item in output:
        if not isinstance(item, dict):
            continue
        for content in item.get("content") or []:
            if isinstance(content, dict) and isinstance(content.get("text"), str):
                parts.append(content["text"])
    return "\n".join(parts).strip()


def _parse_json(text: str) -> dict[str, Any]:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LLMJSONError(f"Model did not return valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise LLMJSONError("Model JSON is not an object")
    return parsed


def _compact(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text[:limit]


def _page_block(page: PageSnapshot, limit: int = 3500) -> str:
    headings = " | ".join(page.headings[:12]) or "(none)"
    body = _compact(page.markdown, limit)
    return (
        f"URL: {page.url}\n"
        f"FINAL URL: {page.final_url}\n"
        f"TITLE: {page.title or '(none)'}\n"
        f"META: {page.meta_description or '(none)'}\n"
        f"HEADINGS: {headings}\n"
        f"EXCERPT: {body}\n"
    )


def brand_facts(pages: Iterable[PageSnapshot]) -> list[str]:
    facts: list[str] = []
    for page in pages:
        if not page.ok:
            continue
        facts.append(
            f"Source: {page.url}\nTitle: {page.title}\nMeta: {page.meta_description}\n"
            f"Headings: {' | '.join(page.headings[:10])}\nExcerpt: {_compact(page.markdown, 1200)}"
        )
    return facts


@dataclass
class DraftResult:
    action_type: str
    target_url: str
    title: str
    diagnosis: str
    evidence: list[dict[str, str]]
    draft: str
    confidence: float


class LLMClient:
    def __init__(
        self,
        gateway_url: str,
        budget: BudgetGuard,
        model: str,
        tagging_model: str | None = None,
        client: httpx.AsyncClient | None = None,
        timeout: float = 120.0,
    ) -> None:
        self.gateway_url = gateway_url.rstrip("/")
        self.budget = budget
        self.model = model
        self.tagging_model = tagging_model or model
        self._client = client
        self._owns_client = client is None
        self.timeout = timeout

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout)
        return self._client

    async def call_json(
        self,
        instructions: str,
        user_text: str,
        schema: dict[str, Any],
        schema_name: str,
        model: str,
        max_output_tokens: int,
        temperature: float = 0.2,
    ) -> dict[str, Any]:
        estimated = self.budget.estimate_cost(len(instructions) + len(user_text), max_output_tokens)
        await self.budget.ensure_can_spend(estimated)

        payload = {
            "model": model,
            "instructions": instructions,
            "input": [
                {
                    "role": "user",
                    "content": [{"type": "input_text", "text": user_text}],
                }
            ],
            "max_output_tokens": max_output_tokens,
            "temperature": temperature,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": schema_name,
                    "strict": True,
                    "schema": schema,
                }
            },
        }

        last_error: Exception | None = None
        for attempt in range(3):
            try:
                client = await self._get_client()
                response = await client.post(f"{self.gateway_url}/v1/responses", json=payload)
                if response.status_code == 429:
                    body = response.text.lower()
                    if "spend_cap" in body or "insufficient_quota" in body:
                        raise SpendCapReached("Gateway spend cap reached during model call")
                    await asyncio.sleep(1.5 * (attempt + 1))
                    last_error = LLMError("Gateway rate limited the request")
                    continue
                if response.status_code >= 500:
                    await asyncio.sleep(1.0 * (attempt + 1))
                    last_error = LLMError(f"Gateway returned HTTP {response.status_code}")
                    continue
                if response.status_code >= 400:
                    raise LLMError(f"Gateway returned HTTP {response.status_code}: {response.text[:400]}")
                data = response.json()
                if data.get("status") == "incomplete":
                    raise LLMError("Gateway response was incomplete (token limit or upstream truncation)")
                text = _extract_output_text(data)
                if not text:
                    raise LLMJSONError("Gateway returned no output text")
                parsed = _parse_json(text)
                await self.budget.record_call()
                return parsed
            except (SpendCapReached, BudgetUnavailable):
                raise
            except LLMJSONError:
                raise
            except (httpx.HTTPError, ValueError) as exc:
                last_error = exc
                await asyncio.sleep(0.8 * (attempt + 1))
            except LLMError:
                raise
        raise LLMError(f"LLM call failed after retries: {last_error}")

    async def tag_brands(
        self,
        prompt: str,
        answer_excerpts: Iterable[str],
        max_tokens: int = 1200,
        temperature: float = 0.1,
    ) -> list[str]:
        excerpts = "\n\n---\n\n".join(_compact(x, 5000) for x in answer_excerpts if x)
        user_text = f"PROMPT:\n{prompt}\n\nAI ANSWER EXCERPTS:\n{excerpts or '(none)'}"
        try:
            parsed = await self.call_json(
                TAGGING_SYSTEM,
                user_text,
                TAGGING_SCHEMA,
                "brand_tagging",
                self.tagging_model,
                max_tokens,
                temperature,
            )
        except (LLMJSONError, LLMError):
            return []
        names: list[str] = []
        seen: set[str] = set()
        for item in parsed.get("brands") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not (1 < len(name) <= 80):
                continue
            key = name.lower()
            if key in seen:
                continue
            if key in {"ai", "youtube", "tiktok", "instagram", "reels", "shorts", "podcast", "video", "clips"}:
                continue
            seen.add(key)
            names.append(name)
        return names

    async def diagnose_and_draft(
        self,
        prompt: str,
        brands: Iterable[str],
        evidence_pages: Iterable[PageSnapshot],
        brand_pages: Iterable[PageSnapshot],
        max_tokens: int = 4096,
        temperature: float = 0.2,
    ) -> DraftResult:
        evidence_list = [p for p in evidence_pages if p.ok]
        brand_list = [p for p in brand_pages if p.ok]
        evidence_urls = "\n".join(f"- {p.url}" for p in evidence_list)
        facts = "\n\n".join(brand_facts(brand_list)) or "(no RelatiV pages could be crawled)"
        evidence_blocks = "\n\n".join(_page_block(p) for p in evidence_list)
        brand_blocks = "\n\n".join(_page_block(p) for p in brand_list)
        user_text = (
            f"BUYER PROMPT:\n{prompt}\n\n"
            f"BRANDS MENTIONED:\n{', '.join(brands) or '(none extracted)'}\n\n"
            f"CITED PAGES THAT WERE CRAWLED (use only these URLs as evidence):\n{evidence_urls}\n\n"
            f"CITED PAGE EXCERPTS:\n{evidence_blocks}\n\n"
            f"RELATIV PAGES AND FACTS:\n{facts}\n\n"
            f"RELATIV PAGE EXCERPTS:\n{brand_blocks}\n\n"
            "Choose one action. Cite at least one supplied URL. Write the draft."
        )
        try:
            parsed = await self.call_json(
                DIAGNOSIS_SYSTEM,
                user_text,
                DIAGNOSIS_SCHEMA,
                "gap_action",
                self.model,
                max_tokens,
                temperature,
            )
        except (LLMJSONError, LLMError) as exc:
            raise LLMError(f"Diagnosis failed: {exc}") from exc

        evidence: list[dict[str, str]] = []
        for item in parsed.get("evidence") or []:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").strip()
            if not url:
                continue
            evidence.append(
                {
                    "url": url,
                    "quote": str(item.get("quote") or "").strip(),
                    "has": str(item.get("has") or "").strip(),
                    "we_lack": str(item.get("we_lack") or "").strip(),
                }
            )
        return DraftResult(
            action_type=str(parsed.get("action_type") or ""),
            target_url=str(parsed.get("target_url") or "").strip(),
            title=str(parsed.get("title") or "").strip(),
            diagnosis=str(parsed.get("diagnosis") or "").strip(),
            evidence=evidence,
            draft=str(parsed.get("draft") or "").strip(),
            confidence=float(parsed.get("confidence") or 0.0),
        )

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None


# --- Draft fact guard -------------------------------------------------------

MONEY_RE = re.compile(r"\$\s?\d[\d,]*(?:\.\d+)?")
PERCENT_RE = re.compile(r"\b\d+(?:\.\d+)?\s?%")
COUNT_RE = re.compile(
    r"\b\d[\d,]*\+?\s+(?:users|customers|creators|agencies|clients|businesses|videos|clips|podcasts|channels|downloads|reviews|ratings)\b",
    re.IGNORECASE,
)


def extract_claims(text: str) -> list[str]:
    claims: list[str] = []
    for pattern in (MONEY_RE, PERCENT_RE, COUNT_RE):
        claims.extend(match.group(0).strip() for match in pattern.finditer(text or ""))
    return claims


def unsupported_claims(draft: str, facts_corpus: str) -> list[str]:
    corpus = re.sub(r"\s+", " ", facts_corpus or "").lower()
    missing: list[str] = []
    for claim in extract_claims(draft):
        normalized = re.sub(r"\s+", " ", claim).lower()
        if normalized not in corpus:
            missing.append(claim)
    return missing


def safe_fallback_draft(
    action_type: str,
    prompt: str,
    evidence: Iterable[dict[str, str]],
    brand_pages: Iterable[PageSnapshot],
) -> str:
    urls = [e.get("url", "") for e in evidence if e.get("url")]
    evidence_lines = "\n".join(f"- {u}" for u in urls)
    page_titles = [p.title for p in brand_pages if p.ok and p.title]
    if action_type == "third_party_listing":
        return (
            f"# Outreach draft: {prompt}\n\n"
            "Subject: RelatiV consideration for your AI clipping roundup\n\n"
            "Hi team,\n\n"
            "I’m Deepraj from RelatiV. We make an AI video clipper that turns long videos and YouTube links "
            "into captioned 9:16 clips for TikTok, Reels and Shorts. If you maintain a comparison or resource "
            "page for this category, I’d be glad to send the details you need to evaluate RelatiV for inclusion.\n\n"
            "A factual blurb you can use or edit:\n\n"
            "> RelatiV turns long videos and YouTube links into captioned vertical clips. Creators can describe "
            "their intended audience and creative preferences, review suggested moments, and export clips for "
            "TikTok, Reels and Shorts. New users can try two clips free without a card.\n\n"
            "Would it help if I sent a short product walkthrough and the current plan details?\n\n"
            "Thanks,\nDeepraj\nRelatiV\nhttps://www.relativclips.com\n\n"
            f"Evidence considered:\n{evidence_lines or '- (none)'}\n"
        )
    heading = prompt.strip().rstrip("?")
    return (
        f"# Content brief: {heading}\n\n"
        f"## Goal\nAnswer the buyer prompt in RelatiV's own words: {prompt}\n\n"
        "## Suggested structure\n"
        f"1. H1 that states the outcome: {heading}\n"
        "2. A short answer in the first 80 words.\n"
        "3. A step-by-step workflow using RelatiV.\n"
        "4. A comparison table with the alternatives named in the prompt.\n"
        "5. An FAQ with the exact questions buyers ask.\n"
        "6. Internal links to RelatiV's plans, relevant use-case page, and creator-taste page.\n\n"
        f"## Existing RelatiV pages to reference\n"
        + ("\n".join(f"- {t}" for t in page_titles) if page_titles else "- (no matching page found)")
        + f"\n\n## Evidence to address\n{evidence_lines or '- (none)'}\n\n"
        "## Guardrails\n"
        "Use only facts published on relativclips.com. Do not invent reviews, ratings, customer counts, "
        "awards, or performance claims.\n"
    )
