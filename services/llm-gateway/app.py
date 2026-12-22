"""OpenAI Responses API gateway to Jarvislabs Token Factory with hard USD spend cap."""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import yaml
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

CONFIG_PATH = Path(os.environ.get("CONFIG_PATH", "/config/config.yaml"))
LEDGER_PATH = Path(os.environ.get("SPEND_LEDGER_PATH", "/data/spend_ledger.json"))
JARVISLABS_BASE_URL = os.environ.get("JARVISLABS_BASE_URL", "https://models.jarvislabs.net/v1").rstrip("/")
DEFAULT_MODEL = os.environ.get("JARVISLABS_MODEL", "deepseek-v4.1-flash-1214")
SPEND_CAP_USD = float(os.environ.get("SPEND_CAP_USD", "10.0"))
VERIFY_CITATIONS = os.environ.get("VERIFY_CITATIONS", "1") == "1"

# Map Elmo's hardcoded internal research model aliases to our configured Jarvislabs model.
MODEL_ALIASES: dict[str, str] = {
    "gpt-6-luna": DEFAULT_MODEL,
    "gpt-5-mini": DEFAULT_MODEL,
    "gpt-4o": DEFAULT_MODEL,
    "gpt-4o-mini": DEFAULT_MODEL,
}

# Fallback pricing per 1M tokens (USD) matching https://models.jarvislabs.net/v1/public/models.
DEFAULT_PRICING: dict[str, dict[str, float]] = {
    "deepseek-v4.1-flash-1214": {"input": 0.07, "cached_input": 0.003, "output": 0.49},
    "deepseek-v4.1-flash-1017": {"input": 0.07, "cached_input": 0.003, "output": 0.49},
    "glm-5.3-flash": {"input": 0.075, "cached_input": 0.015, "output": 0.25},
    "qwen-4-35b-a3b": {"input": 0.06, "cached_input": 0.006, "output": 0.45},
    "gemma-4-31b-it": {"input": 0.14, "cached_input": 0.05, "output": 0.40},
}

# Per-model thinking controls from Jarvislabs /v1/public/models so content is never starved.
MODEL_THINKING_PARAMS: dict[str, dict[str, Any]] = {
    "deepseek-v4.1-flash-1214": {"chat_template_kwargs": {"thinking": False}},
    "deepseek-v4.1-flash-1017": {"chat_template_kwargs": {"thinking": False}},
    "qwen-4-35b-a3b": {"chat_template_kwargs": {"enable_thinking": False}},
    "gemma-4-31b-it": {"chat_template_kwargs": {"enable_thinking": False}},
    # glm-5.3-flash does not support disabling thinking, so use low effort + generous token cap.
    "glm-5.3-flash": {"reasoning_effort": "low"},
}

URL_PATTERN = re.compile(r"https?://[^\s\)\]>\"'`]+", re.IGNORECASE)
BARE_DOMAIN_PATTERN = re.compile(
    r"(?<![/@\w.])([a-z0-9][a-z0-9-]{1,62}\.(?:com|ai|pro|app|io|co|org|net))\b",
    re.IGNORECASE,
)
DOMAIN_STOPWORDS = {"e.g", "i.e", "node.js", "next.js", "vue.js", "react.js"}

_ledger_lock = asyncio.Lock()
_url_cache: dict[str, tuple[bool, str, float]] = {}
_URL_CACHE_TTL_S = 3600.0


def load_pricing() -> dict[str, dict[str, float]]:
    """Load model token pricing from config.yaml with safe defaults."""
    pricing = dict(DEFAULT_PRICING)
    if CONFIG_PATH.exists():
        raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
        cfg_pricing = (raw.get("spend_cap") or {}).get("model_pricing_per_million") or {}
        for model_id, rates in cfg_pricing.items():
            if isinstance(rates, dict):
                pricing[model_id] = {
                    "input": float(rates.get("input", 0.07)),
                    "cached_input": float(rates.get("cached_input", 0.003)),
                    "output": float(rates.get("output", 0.49)),
                }
    return pricing


def load_spend_cap() -> float:
    """Resolve effective spend cap from environment or config.yaml."""
    env_cap = os.environ.get("SPEND_CAP_USD")
    if env_cap:
        return float(env_cap)
    if CONFIG_PATH.exists():
        raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
        cap = (raw.get("spend_cap") or {}).get("max_usd")
        if cap is not None:
            return float(cap)
    return 10.0


class SpendLedger:
    """Atomic JSON-backed cumulative USD spend tracker."""

    def __init__(self, path: Path, cap_usd: float) -> None:
        self.path = path
        self.cap_usd = cap_usd

    def read(self) -> dict[str, Any]:
        if not self.path.exists():
            return {
                "cap_usd": self.cap_usd,
                "spent_usd": 0.0,
                "total_calls": 0,
                "total_input_tokens": 0,
                "total_cached_tokens": 0,
                "total_output_tokens": 0,
                "by_model": {},
            }
        data = json.loads(self.path.read_text(encoding="utf-8"))
        data["cap_usd"] = self.cap_usd
        return data

    def write(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def check_available(self) -> dict[str, Any]:
        state = self.read()
        if state["spent_usd"] >= self.cap_usd:
            raise HTTPException(
                status_code=429,
                detail={
                    "error": {
                        "message": f"Spend cap of ${self.cap_usd:.4f} reached (spent ${state['spent_usd']:.6f}).",
                        "type": "insufficient_quota",
                        "code": "spend_cap_reached",
                    }
                },
            )
        return state

    def record_usage(
        self,
        model: str,
        prompt_tokens: int,
        cached_tokens: int,
        completion_tokens: int,
        rates: dict[str, float],
    ) -> dict[str, Any]:
        uncached_input = max(0, prompt_tokens - cached_tokens)
        cost = (
            (uncached_input / 1_000_000.0) * rates["input"]
            + (cached_tokens / 1_000_000.0) * rates["cached_input"]
            + (completion_tokens / 1_000_000.0) * rates["output"]
        )
        state = self.read()
        state["spent_usd"] = round(float(state["spent_usd"]) + cost, 8)
        state["total_calls"] = int(state["total_calls"]) + 1
        state["total_input_tokens"] = int(state["total_input_tokens"]) + prompt_tokens
        state["total_cached_tokens"] = int(state["total_cached_tokens"]) + cached_tokens
        state["total_output_tokens"] = int(state["total_output_tokens"]) + completion_tokens
        model_stats = state.setdefault("by_model", {}).setdefault(
            model, {"calls": 0, "spent_usd": 0.0, "input_tokens": 0, "output_tokens": 0}
        )
        model_stats["calls"] += 1
        model_stats["spent_usd"] = round(model_stats["spent_usd"] + cost, 8)
        model_stats["input_tokens"] += prompt_tokens
        model_stats["output_tokens"] += completion_tokens
        self.write(state)
        return state


def resolve_model(requested_model: str | None) -> str:
    if not requested_model:
        return DEFAULT_MODEL
    return MODEL_ALIASES.get(requested_model, requested_model)


def _extract_content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    return ""


def responses_input_to_messages(body: dict[str, Any]) -> list[dict[str, str]]:
    """Convert OpenAI Responses API `instructions` + `input` into Chat Completions `messages`."""
    messages: list[dict[str, str]] = []
    instructions = body.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        messages.append({"role": "system", "content": instructions.strip()})

    raw_input = body.get("input")
    if isinstance(raw_input, str):
        messages.append({"role": "user", "content": raw_input})
    elif isinstance(raw_input, list):
        for item in raw_input:
            if isinstance(item, str):
                messages.append({"role": "user", "content": item})
            elif isinstance(item, dict):
                role = item.get("role", "user")
                if role == "developer":
                    role = "system"
                text = _extract_content_text(item.get("content"))
                if text:
                    messages.append({"role": role, "content": text})

    if not messages:
        raise HTTPException(status_code=400, detail="Missing input messages")
    return messages


def build_chat_payload(body: dict[str, Any], resolved_model: str) -> dict[str, Any]:
    """Translate an OpenAI Responses API request into Jarvislabs Chat Completions format."""
    messages = responses_input_to_messages(body)
    requested_max = body.get("max_output_tokens") or 4096
    # Thinking-mandatory models like glm-5.3-flash consume part of max_tokens on reasoning.
    min_tokens = 4096 if resolved_model == "glm-5.3-flash" else 2048
    max_tokens = max(int(requested_max), min_tokens)

    payload: dict[str, Any] = {
        "model": resolved_model,
        "messages": messages,
        "max_tokens": max_tokens,
    }
    if body.get("temperature") is not None:
        payload["temperature"] = body["temperature"]
    if body.get("top_p") is not None:
        payload["top_p"] = body["top_p"]

    thinking_cfg = MODEL_THINKING_PARAMS.get(resolved_model)
    if thinking_cfg:
        payload.update(thinking_cfg)

    text_cfg = body.get("text")
    if isinstance(text_cfg, dict) and isinstance(text_cfg.get("format"), dict):
        fmt = text_cfg["format"]
        if fmt.get("type") == "json_schema" and "schema" in fmt:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": fmt.get("name", "structured_output"),
                    "strict": bool(fmt.get("strict", True)),
                    "schema": fmt["schema"],
                },
            }
        elif fmt.get("type") == "json_object":
            payload["response_format"] = {"type": "json_object"}

    return payload


def extract_candidate_urls(text: str) -> list[tuple[str, str, int, int]]:
    """Extract explicit URLs and standalone domain mentions from model output text."""
    candidates: list[tuple[str, str, int, int]] = []
    seen_urls: set[str] = set()

    for match in URL_PATTERN.finditer(text):
        raw = match.group(0).rstrip(".,;:!?)")
        parsed = urlparse(raw)
        if parsed.scheme in {"http", "https"} and parsed.netloc and raw not in seen_urls:
            seen_urls.add(raw)
            candidates.append((raw, parsed.netloc.removeprefix("www."), match.start(), match.end()))

    for match in BARE_DOMAIN_PATTERN.finditer(text):
        domain = match.group(1).lower()
        if domain in DOMAIN_STOPWORDS:
            continue
        url = f"https://{domain}"
        # Skip if already covered by a full URL with the same host.
        if any(urlparse(u).netloc.removeprefix("www.").lower() == domain.removeprefix("www.") for u in seen_urls):
            continue
        seen_urls.add(url)
        candidates.append((url, domain, match.start(), match.end()))

    return candidates[:15]


async def check_url_live(client: httpx.AsyncClient, url: str) -> tuple[bool, str]:
    """Verify a URL responds with HTTP < 400 and return (is_live, final_url)."""
    now = time.monotonic()
    cached = _url_cache.get(url)
    if cached and now - cached[2] < _URL_CACHE_TTL_S:
        return cached[0], cached[1]

    live = False
    final_url = url
    headers = {"User-Agent": "RelatiV-AEO-Gateway/1.0"}
    try:
        resp = await client.head(url, headers=headers, follow_redirects=True, timeout=4.0)
        if resp.status_code == 405 or resp.status_code >= 400:
            resp = await client.get(
                url,
                headers={**headers, "Range": "bytes=0-512"},
                follow_redirects=True,
                timeout=5.0,
            )
        live = resp.status_code < 400
        if live:
            final_url = str(resp.url)
    except httpx.HTTPError:
        live = False

    _url_cache[url] = (live, final_url, now)
    return live, final_url


async def build_url_annotations(client: httpx.AsyncClient, text: str) -> list[dict[str, Any]]:
    """Build OpenAI `url_citation` annotations for verified live URLs found in the answer."""
    candidates = extract_candidate_urls(text)
    if not candidates:
        return []
    if not VERIFY_CITATIONS:
        return [
            {
                "type": "url_citation",
                "url": url,
                "title": title,
                "start_index": start,
                "end_index": end,
            }
            for url, title, start, end in candidates
        ]

    checks = await asyncio.gather(*(check_url_live(client, url) for url, _, _, _ in candidates))
    annotations: list[dict[str, Any]] = []
    seen_final: set[str] = set()
    for (_, title, start, end), (is_live, final_url) in zip(candidates, checks):
        if is_live and final_url not in seen_final:
            seen_final.add(final_url)
            annotations.append(
                {
                    "type": "url_citation",
                    "url": final_url,
                    "title": title,
                    "start_index": start,
                    "end_index": end,
                }
            )
    return annotations


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.http = httpx.AsyncClient(timeout=90.0)
    app.state.pricing = load_pricing()
    app.state.ledger = SpendLedger(LEDGER_PATH, load_spend_cap())
    try:
        yield
    finally:
        await app.state.http.aclose()


app = FastAPI(title="RelatiV Jarvislabs OpenAI-Responses Gateway", lifespan=lifespan)


@app.get("/health")
async def health() -> dict[str, Any]:
    state = app.state.ledger.read()
    return {
        "status": "ok",
        "spent_usd": state["spent_usd"],
        "cap_usd": state["cap_usd"],
        "remaining_usd": round(max(0.0, state["cap_usd"] - state["spent_usd"]), 6),
    }


@app.get("/budget")
async def budget() -> dict[str, Any]:
    state = app.state.ledger.read()
    state["remaining_usd"] = round(max(0.0, state["cap_usd"] - state["spent_usd"]), 6)
    return state


@app.post("/v1/responses")
async def create_response(request: Request) -> JSONResponse:
    api_key = os.environ.get("JARVISLABS_API_KEY", "").strip()
    if not api_key:
        raise HTTPException(status_code=500, detail="JARVISLABS_API_KEY is not configured")

    body = await request.json()
    if body.get("stream"):
        raise HTTPException(status_code=400, detail="Streaming is not enabled on this gateway")

    async with _ledger_lock:
        app.state.ledger.check_available()

    requested_model = body.get("model")
    resolved_model = resolve_model(requested_model)
    payload = build_chat_payload(body, resolved_model)

    upstream = await app.state.http.post(
        f"{JARVISLABS_BASE_URL}/chat/completions",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        json=payload,
    )

    if upstream.status_code >= 400:
        return JSONResponse(status_code=upstream.status_code, content={"error": upstream.text})

    data = upstream.json()
    choice = (data.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    content_text = message.get("content") or ""
    if not content_text and message.get("reasoning"):
        content_text = message["reasoning"]

    usage = data.get("usage") or {}
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    cached_tokens = int(((usage.get("prompt_tokens_details") or {}).get("cached_tokens")) or 0)
    reasoning_tokens = int(((usage.get("completion_tokens_details") or {}).get("reasoning_tokens")) or 0)

    rates = app.state.pricing.get(resolved_model, DEFAULT_PRICING[DEFAULT_MODEL])
    async with _ledger_lock:
        app.state.ledger.record_usage(
            resolved_model,
            prompt_tokens=prompt_tokens,
            cached_tokens=cached_tokens,
            completion_tokens=completion_tokens,
            rates=rates,
        )

    annotations = await build_url_annotations(app.state.http, content_text)
    finish_reason = choice.get("finish_reason")
    status = "incomplete" if finish_reason == "length" else "completed"

    response_body = {
        "id": f"resp_{uuid.uuid4().hex}",
        "object": "response",
        "created_at": int(time.time()),
        "status": status,
        "model": requested_model or resolved_model,
        "output": [
            {
                "id": f"msg_{uuid.uuid4().hex}",
                "type": "message",
                "role": "assistant",
                "status": status,
                "content": [
                    {
                        "type": "output_text",
                        "text": content_text,
                        "annotations": annotations,
                    }
                ],
            }
        ],
        "usage": {
            "input_tokens": prompt_tokens,
            "input_tokens_details": {"cached_tokens": cached_tokens},
            "output_tokens": completion_tokens,
            "output_tokens_details": {"reasoning_tokens": reasoning_tokens},
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }
    return JSONResponse(status_code=200, content=response_body)
