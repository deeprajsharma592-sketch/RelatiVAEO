"""Read-only MCP server exposing the latest gap actions.

The outreach agent can list, search, and read actions and the report. There is
deliberately no tool that writes, sends, publishes, or changes status.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Annotated, Any

from mcp.server import MCPServer
from mcp.types import ToolAnnotations
from pydantic import Field

from .actions import load_actions

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False, destructive_hint=False, idempotent_hint=True)


def _base_dir() -> Path:
    return Path(os.environ.get("GAP_ACTIONS_DIR", "/data/gap-analysis"))


def _run_dir(run_id: str | None = None) -> Path:
    base = _base_dir()
    if run_id:
        return base / "runs" / run_id
    latest = base / "latest"
    if latest.exists():
        return latest
    return base / "latest-files"


def _actions_path(run_id: str | None = None) -> Path:
    return _run_dir(run_id) / "actions.json"


def _report_path(run_id: str | None = None) -> Path:
    return _run_dir(run_id) / "report.md"


def _summary(action: dict[str, Any]) -> dict[str, Any]:
    evidence = action.get("evidence") or []
    evidence_url = action.get("evidence_url") or (evidence[0].get("url") if evidence else "")
    return {
        "id": action.get("id"),
        "rank": action.get("rank"),
        "title": action.get("title"),
        "prompt": action.get("prompt"),
        "type": action.get("type"),
        "target_url": action.get("target_url"),
        "evidence_url": evidence_url,
        "status": action.get("status"),
        "score": action.get("score"),
        "confidence": action.get("confidence"),
        "brands": action.get("brands") or [],
    }


mcp = MCPServer(
    "RelatiV AEO Actions",
    instructions=(
        "Read-only access to RelatiV's evidence-backed AEO/GEO action queue. "
        "Use list_actions to see the ranked queue, search_actions to filter it, "
        "get_action for one full draft, and get_report for the Markdown report. "
        "This server cannot send, publish, or change anything."
    ),
)


@mcp.tool(title="List gap actions", annotations=READ_ONLY)
def list_actions(
    status: Annotated[str | None, Field(description="Optional status filter; only 'draft' exists.")] = None,
    action_type: Annotated[
        str | None,
        Field(description="Optional type: new_page, page_fix, or third_party_listing."),
    ] = None,
    limit: Annotated[int, Field(ge=1, le=200, description="Maximum actions to return.")] = 50,
    run_id: Annotated[str | None, Field(description="Optional run id; omit for the latest run.")] = None,
) -> dict[str, Any]:
    """Return the ranked action queue as compact summaries."""
    payload = load_actions(_actions_path(run_id))
    actions = [a for a in payload.get("actions") or [] if isinstance(a, dict)]
    if status:
        actions = [a for a in actions if a.get("status") == status]
    if action_type:
        actions = [a for a in actions if a.get("type") == action_type]
    actions = sorted(actions, key=lambda a: (int(a.get("rank") or 10**9), str(a.get("id") or "")))
    return {
        "run_id": payload.get("run_id"),
        "generated_at": payload.get("generated_at"),
        "count": len(actions),
        "actions": [_summary(a) for a in actions[:limit]],
        "missing": bool(payload.get("missing")),
        "path": payload.get("path"),
    }


@mcp.tool(title="Get one gap action", annotations=READ_ONLY)
def get_action(
    action_id: Annotated[str, Field(description="Exact action id, e.g. act_ab12cd34ef56.")],
    run_id: Annotated[str | None, Field(description="Optional run id; omit for the latest run.")] = None,
) -> dict[str, Any]:
    """Return one full action, including its evidence and draft."""
    payload = load_actions(_actions_path(run_id))
    for action in payload.get("actions") or []:
        if isinstance(action, dict) and action.get("id") == action_id:
            return action
    raise ValueError(f"Unknown action id: {action_id}")


@mcp.tool(title="Search gap actions", annotations=READ_ONLY)
def search_actions(
    query: Annotated[str, Field(min_length=2, description="Case-insensitive text to match in prompt, title, diagnosis, draft, or brands.")],
    limit: Annotated[int, Field(ge=1, le=100, description="Maximum actions to return.")] = 20,
    run_id: Annotated[str | None, Field(description="Optional run id; omit for the latest run.")] = None,
) -> dict[str, Any]:
    """Search the action queue for a phrase."""
    needle = query.lower()
    payload = load_actions(_actions_path(run_id))
    hits: list[dict[str, Any]] = []
    for action in payload.get("actions") or []:
        if not isinstance(action, dict):
            continue
        haystack = " ".join(
            str(action.get(key) or "")
            for key in ("id", "title", "prompt", "type", "target_url", "diagnosis", "draft")
        ) + " " + " ".join(str(x) for x in (action.get("brands") or []))
        if needle in haystack.lower():
            hits.append(_summary(action))
    return {
        "run_id": payload.get("run_id"),
        "query": query,
        "count": len(hits),
        "actions": hits[:limit],
    }


@mcp.tool(title="Get the gap report", annotations=READ_ONLY)
def get_report(
    run_id: Annotated[str | None, Field(description="Optional run id; omit for the latest run.")] = None,
) -> dict[str, Any]:
    """Return the full ranked Markdown report."""
    path = _report_path(run_id)
    if not path.exists():
        return {"run_id": run_id, "markdown": "", "missing": True, "path": str(path)}
    return {"run_id": run_id, "markdown": path.read_text(encoding="utf-8"), "missing": False, "path": str(path)}


@mcp.tool(title="Get run summary", annotations=READ_ONLY)
def get_run_summary(
    run_id: Annotated[str | None, Field(description="Optional run id; omit for the latest run.")] = None,
) -> dict[str, Any]:
    """Return run metadata, spend, stats, limitations, and skipped prompts without the full drafts."""
    payload = load_actions(_actions_path(run_id))
    return {
        "run_id": payload.get("run_id"),
        "generated_at": payload.get("generated_at"),
        "window": payload.get("window"),
        "brand": payload.get("brand"),
        "model": payload.get("model"),
        "spend": payload.get("spend"),
        "stats": payload.get("stats"),
        "limitations": payload.get("limitations"),
        "action_count": len(payload.get("actions") or []),
        "skipped_count": len(payload.get("skipped") or []),
        "skipped": payload.get("skipped") or [],
        "crawl_errors": payload.get("crawl_errors") or [],
        "missing": bool(payload.get("missing")),
        "path": payload.get("path"),
    }


@mcp.tool(title="List runs", annotations=READ_ONLY)
def list_runs() -> dict[str, Any]:
    """List completed analysis runs available on disk, newest first."""
    base = _base_dir() / "runs"
    runs: list[dict[str, Any]] = []
    if base.exists():
        for child in sorted(base.iterdir(), key=lambda p: p.name, reverse=True):
            actions = child / "actions.json"
            if not actions.exists():
                continue
            meta: dict[str, Any] = {"run_id": child.name}
            try:
                raw = json.loads(actions.read_text(encoding="utf-8"))
                meta.update(
                    {
                        "generated_at": raw.get("generated_at"),
                        "action_count": len(raw.get("actions") or []),
                        "skipped_count": len(raw.get("skipped") or []),
                    }
                )
            except (OSError, json.JSONDecodeError):
                pass
            runs.append(meta)
    return {"count": len(runs), "runs": runs}


def run_server() -> None:
    transport = os.environ.get("MCP_TRANSPORT", "stdio").strip().lower()
    if transport in {"http", "streamable-http", "streamable_http"}:
        mcp.run(
            transport="streamable-http",
            host=os.environ.get("MCP_HOST", "127.0.0.1"),
            port=int(os.environ.get("MCP_PORT", "8025")),
        )
    else:
        mcp.run()


if __name__ == "__main__":
    run_server()
