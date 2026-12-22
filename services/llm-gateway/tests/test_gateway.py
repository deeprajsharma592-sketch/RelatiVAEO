"""Unit tests for the Jarvislabs OpenAI-Responses gateway."""

from pathlib import Path
import sys

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app as gw  # noqa: E402


def test_spend_ledger_enforces_cap(tmp_path: Path) -> None:
    ledger = gw.SpendLedger(tmp_path / "spend.json", cap_usd=0.01)
    rates = {"input": 0.07, "cached_input": 0.003, "output": 0.49}

    ledger.check_available()
    state = ledger.record_usage("deepseek-v4.1-flash-1214", prompt_tokens=100_000, cached_tokens=0, completion_tokens=10_000, rates=rates)
    assert state["spent_usd"] == pytest.approx(0.0119, rel=1e-4)

    with pytest.raises(HTTPException) as exc:
        ledger.check_available()
    assert exc.value.status_code == 429
    assert exc.value.detail["error"]["code"] == "spend_cap_reached"


def test_build_chat_payload_translates_responses_and_thinking() -> None:
    body = {
        "model": "gpt-6-luna",
        "instructions": "Be brief.",
        "input": [
            {"role": "user", "content": [{"type": "input_text", "text": "Analyze this"}]}
        ],
        "text": {
            "format": {
                "type": "json_schema",
                "name": "brand_info",
                "strict": True,
                "schema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
            }
        },
        "max_output_tokens": 500,
    }
    resolved = gw.resolve_model(body["model"])
    assert resolved == gw.DEFAULT_MODEL

    payload = gw.build_chat_payload(body, resolved)
    assert payload["model"] == gw.DEFAULT_MODEL
    assert payload["messages"] == [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "Analyze this"},
    ]
    assert payload["max_tokens"] >= 2048
    assert payload["response_format"]["type"] == "json_schema"
    assert payload["chat_template_kwargs"] == {"thinking": False}


def test_glm_uses_low_reasoning_effort_instead_of_toggle() -> None:
    payload = gw.build_chat_payload({"input": "hello"}, "glm-5.3-flash")
    assert payload["reasoning_effort"] == "low"
    assert payload["max_tokens"] >= 4096
    assert "chat_template_kwargs" not in payload


def test_extract_candidate_urls_reads_explicit_urls_and_domains() -> None:
    text = "Try Opus Clip (https://www.opus.pro/pricing), Vizard (vizard.ai), and Klap (klap.app)."
    urls = [u for u, _, _, _ in gw.extract_candidate_urls(text)]
    assert "https://www.opus.pro/pricing" in urls
    assert "https://vizard.ai" in urls
    assert "https://klap.app" in urls
    assert "https://opus.pro" not in urls
