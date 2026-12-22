"""Tests for the read-only MCP server surface and its artifact-backed tools."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp import Client
from mcp.server.mcpserver.exceptions import UnexpectedToolError

from gap_analyser import mcp_server

pytestmark = pytest.mark.anyio

RUN_ID = "run-2026-02-01"
REPORT_MARKDOWN = "# RelatiV gap report\n\n1. Add an AI clipping comparison page.\n"

ACTION_ONE = {
    "id": "act_aaaa1111bbbb",
    "rank": 1,
    "score": 0.91,
    "title": "Add an AI clipping comparison page",
    "prompt_id": "p1",
    "prompt": "best ai video clipping tools",
    "type": "new_page",
    "target_url": "https://relativclips.com/compare/ai-clipping-tools",
    "evidence": [
        {
            "url": "https://example.com/ai-clipping-review",
            "title": "AI clipping review",
            "citation_count": 2,
            "quote": "RelatiV is mentioned without a detailed comparison.",
            "has": "a comparison of clipping tools",
            "we_lack": "a comparison page",
            "status_code": 200,
            "domain": "example.com",
        }
    ],
    "diagnosis": "We are cited but no comparison page exists.",
    "draft": "RelatiV vs Opus Clip vs Vizard: a side-by-side comparison.",
    "status": "draft",
    "brands": ["RelatiV"],
    "source_run_ids": ["run-2026-01-15"],
    "confidence": 0.82,
    "created_at": "2026-02-01T12:00:00Z",
}

ACTION_TWO = {
    "id": "act_cccc2222dddd",
    "rank": 2,
    "score": 0.64,
    "title": "Clarify pricing on the pricing page",
    "prompt_id": "p2",
    "prompt": "how much does relativ cost",
    "type": "page_fix",
    "target_url": "https://relativclips.com/pricing",
    "evidence": [
        {
            "url": "https://example.org/pricing-roundup",
            "title": "Pricing roundup",
            "citation_count": 1,
            "quote": "Pricing details are unclear.",
            "has": "a pricing table",
            "we_lack": "explicit plan pricing",
            "status_code": 200,
            "domain": "example.org",
        }
    ],
    "diagnosis": "The pricing page lacks explicit tiers.",
    "draft": "Starter, Pro, and Studio tiers with monthly prices.",
    "status": "draft",
    "brands": ["RelatiV", "Opus Clip"],
    "source_run_ids": [],
    "confidence": 0.58,
    "created_at": "2026-02-01T12:00:00Z",
}

ACTIONS_PAYLOAD = {
    "schema_version": 1,
    "run_id": RUN_ID,
    "generated_at": "2026-02-01T12:00:00Z",
    "window": {"start": "2026-01-25T00:00:00Z", "end": "2026-02-01T00:00:00Z"},
    "brand": {"id": "relativ", "name": "RelatiV"},
    "model": "deepseek-v4.1-flash-1214",
    "spend": {"usd": 0.12, "calls": 4},
    "stats": {"prompts": 3, "actions": 2},
    "limitations": ["No live consumer AI UI was used."],
    "actions": [ACTION_ONE, ACTION_TWO],
    "skipped": [
        {
            "prompt_id": "p3",
            "prompt": "is klap better than relativ",
            "reason": "budget exhausted",
        }
    ],
    "crawl_errors": [],
}


@pytest.fixture()
def gap_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    base = tmp_path / "gap-actions"
    latest = base / "latest"
    latest.mkdir(parents=True)
    (latest / "actions.json").write_text(json.dumps(ACTIONS_PAYLOAD, indent=2), encoding="utf-8")
    (latest / "report.md").write_text(REPORT_MARKDOWN, encoding="utf-8")

    # Older/newer immutable run directories for list_runs.
    old_run = base / "runs" / "2026-01-15"
    old_run.mkdir(parents=True)
    (old_run / "actions.json").write_text(
        json.dumps(
            {
                "run_id": "2026-01-15",
                "generated_at": "2026-01-15T12:00:00Z",
                "actions": [ACTION_TWO],
                "skipped": [],
            }
        ),
        encoding="utf-8",
    )
    new_run = base / "runs" / RUN_ID
    new_run.mkdir(parents=True)
    (new_run / "actions.json").write_text(
        json.dumps(
            {
                "run_id": RUN_ID,
                "generated_at": "2026-02-01T12:00:00Z",
                "actions": [ACTION_ONE],
                "skipped": ACTIONS_PAYLOAD["skipped"],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("GAP_ACTIONS_DIR", str(base))
    return base


def _tool_data(result: object) -> dict:
    """Decode a JSON dict returned by one of the server's tools."""
    assert getattr(result, "is_error") is False
    content = getattr(result, "content")
    assert content, "tool returned no content"
    block = content[0]
    text = getattr(block, "text", None)
    assert text is not None, "expected a text content block"
    data = json.loads(text)
    assert isinstance(data, dict)
    return data


async def test_list_actions_and_get_action(gap_dir: Path) -> None:
    async with Client(mcp_server.mcp, raise_exceptions=True) as client:
        listed = _tool_data(await client.call_tool("list_actions", {}))
        fetched = _tool_data(await client.call_tool("get_action", {"action_id": ACTION_ONE["id"]}))

    assert listed["run_id"] == RUN_ID
    assert listed["generated_at"] == "2026-02-01T12:00:00Z"
    assert listed["count"] == 2
    assert listed["missing"] is False
    assert [a["id"] for a in listed["actions"]] == [ACTION_ONE["id"], ACTION_TWO["id"]]
    summary = listed["actions"][0]
    assert summary["rank"] == 1
    assert summary["evidence_url"] == "https://example.com/ai-clipping-review"
    assert summary["status"] == "draft"
    assert "draft" not in summary  # summaries omit the long draft text

    assert fetched["id"] == ACTION_ONE["id"]
    assert fetched["draft"] == ACTION_ONE["draft"]
    assert fetched["diagnosis"] == ACTION_ONE["diagnosis"]
    assert fetched["evidence"][0]["url"] == "https://example.com/ai-clipping-review"

    async with Client(mcp_server.mcp, raise_exceptions=True) as client:
        filtered = _tool_data(await client.call_tool("list_actions", {"action_type": "page_fix"}))
        limited = _tool_data(await client.call_tool("list_actions", {"limit": 1}))

    assert filtered["count"] == 1
    assert filtered["actions"][0]["id"] == ACTION_TWO["id"]
    assert limited["count"] == 2
    assert len(limited["actions"]) == 1


async def test_search_actions(gap_dir: Path) -> None:
    async with Client(mcp_server.mcp, raise_exceptions=True) as client:
        hit = _tool_data(await client.call_tool("search_actions", {"query": "comparison"}))
        miss = _tool_data(await client.call_tool("search_actions", {"query": "zzzz-not-present"}))

    assert hit["run_id"] == RUN_ID
    assert hit["query"] == "comparison"
    assert hit["count"] == 1
    assert hit["actions"][0]["id"] == ACTION_ONE["id"]
    assert miss["count"] == 0
    assert miss["actions"] == []


async def test_get_report_and_run_summary(gap_dir: Path) -> None:
    async with Client(mcp_server.mcp, raise_exceptions=True) as client:
        report = _tool_data(await client.call_tool("get_report", {}))
        summary = _tool_data(await client.call_tool("get_run_summary", {}))

    assert report["run_id"] is None
    assert report["missing"] is False
    assert report["markdown"] == REPORT_MARKDOWN
    assert report["path"].endswith("latest/report.md")

    assert summary["run_id"] == RUN_ID
    assert summary["generated_at"] == "2026-02-01T12:00:00Z"
    assert summary["window"]["start"] == "2026-01-25T00:00:00Z"
    assert summary["brand"] == {"id": "relativ", "name": "RelatiV"}
    assert summary["model"] == "deepseek-v4.1-flash-1214"
    assert summary["spend"] == {"usd": 0.12, "calls": 4}
    assert summary["stats"] == {"prompts": 3, "actions": 2}
    assert summary["limitations"] == ["No live consumer AI UI was used."]
    assert summary["action_count"] == 2
    assert summary["skipped_count"] == 1
    assert summary["skipped"][0]["prompt_id"] == "p3"
    assert summary["crawl_errors"] == []
    assert summary["missing"] is False


async def test_list_runs(gap_dir: Path) -> None:
    async with Client(mcp_server.mcp, raise_exceptions=True) as client:
        result = _tool_data(await client.call_tool("list_runs", {}))

    assert result["count"] == 2
    assert [run["run_id"] for run in result["runs"]] == [RUN_ID, "2026-01-15"]
    newest = result["runs"][0]
    assert newest["generated_at"] == "2026-02-01T12:00:00Z"
    assert newest["action_count"] == 1
    assert newest["skipped_count"] == 1


async def test_unknown_action_id_raises(gap_dir: Path) -> None:
    missing_id = "act_doesnotexist"

    async with Client(mcp_server.mcp, raise_exceptions=True) as client:
        result = await client.call_tool("get_action", {"action_id": missing_id})

    # MCP converts a crashing tool into an is_error result rather than raising
    # through the client, so assert the error flag here ...
    assert result.is_error is True

    # ... and assert the registered tool itself raises for the unknown id.
    with pytest.raises(UnexpectedToolError) as excinfo:
        await mcp_server.mcp.call_tool("get_action", {"action_id": missing_id})

    cause = excinfo.value.__cause__
    assert isinstance(cause, ValueError)
    assert "Unknown action id" in str(cause)


async def test_server_exposes_only_read_only_tools(gap_dir: Path) -> None:
    async with Client(mcp_server.mcp, raise_exceptions=True) as client:
        listed = await client.list_tools()

    names = {tool.name for tool in listed.tools}
    assert names == {
        "list_actions",
        "get_action",
        "search_actions",
        "get_report",
        "get_run_summary",
        "list_runs",
    }

    forbidden = ("write", "send", "publish", "delete")
    for name in names:
        lowered = name.lower()
        assert not any(token in lowered for token in forbidden), f"mutating tool exposed: {name}"

    for tool in listed.tools:
        assert tool.annotations is not None
        assert tool.annotations.read_only_hint is True
