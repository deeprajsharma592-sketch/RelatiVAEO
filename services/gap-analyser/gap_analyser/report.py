"""Human-readable ranked Markdown report."""

from __future__ import annotations

import textwrap
from collections import Counter
from typing import Any

from .models import Action, AnalysisResult


def _cell(value: Any, limit: int = 90) -> str:
    text = " ".join(str(value or "").split())
    if len(text) > limit:
        text = text[: max(0, limit - 1)] + "…"
    return text.replace("|", "\\|")


def _action_title(action: Action) -> str:
    if action.title:
        return action.title
    prompt = action.prompt.strip().rstrip("?")
    return prompt[:90]


def _type_label(value: str) -> str:
    return {
        "new_page": "New page",
        "page_fix": "Page fix",
        "third_party_listing": "Third-party listing / outreach",
    }.get(value, value)


def render_report(result: AnalysisResult) -> str:
    lines: list[str] = []
    add = lines.append

    add("# RelatiV AEO/GEO Gap Report")
    add("")
    add(f"**Generated:** {result.generated_at}  ")
    add(f"**Window:** {result.window_start} → {result.window_end}  ")
    add(f"**Brand:** {result.brand_name} (`{result.brand_id}`)  ")
    add(f"**Model:** `{result.model}`  ")
    add(f"**Run:** `{result.run_id}`")
    add("")

    stats = result.stats or {}
    spend = result.spend or {}
    add("## Summary")
    add("")
    add("| Metric | Value |")
    add("| --- | --- |")
    add(f"| Prompts with baseline runs | {stats.get('prompts_with_runs', 0)} |")
    add(f"| Prompts missing RelatiV | {stats.get('missing_prompts', 0)} |")
    add(f"| Evidence-backed actions | {len(result.actions)} |")
    add(f"| Skipped prompts | {len(result.skipped)} |")
    add(f"| Unique evidence URLs | {stats.get('unique_evidence_urls', 0)} |")
    add(f"| Phase 2 spend | ${float(spend.get('phase_spent_usd', 0.0)):.6f} of ${float(spend.get('phase_cap_usd', 0.0)):.2f} |")
    add(f"| Gateway spend | ${float(spend.get('gateway_spent_usd', 0.0)):.6f} of ${float(spend.get('gateway_cap_usd', 0.0)):.2f} |")
    add("")

    add("## Ranked actions")
    add("")
    if not result.actions:
        add("No evidence-backed actions were produced. See **What failed or was left out** below.")
    else:
        add("| # | Prompt | Action | Target | Evidence URL | Cites | Score |")
        add("| ---: | --- | --- | --- | --- | ---: | ---: |")
        for action in result.actions:
            add(
                f"| {action.rank} | {_cell(action.prompt, 75)} | {_type_label(action.type)} | "
                f"{_cell(action.target_url, 60)} | {_cell(action.evidence_url, 60)} | "
                f"{action.evidence[0].citation_count if action.evidence else 0} | {action.score:.1f} |"
            )
    add("")

    for action in result.actions:
        add(f"## {action.rank}. {_action_title(action)}")
        add("")
        add(f"**Prompt:** {action.prompt}  ")
        add(f"**Action:** {_type_label(action.type)}  ")
        add(f"**Target URL:** <{action.target_url}>  ")
        add(f"**Status:** `{action.status}`  ")
        add(f"**Confidence:** {action.confidence:.2f}  ")
        add(f"**Brands mentioned:** {', '.join(action.brands) if action.brands else '(none extracted)'}  ")
        add(f"**Action ID:** `{action.id}`")
        add("")
        add("**Diagnosis**")
        add("")
        add(textwrap.dedent(action.diagnosis).strip())
        add("")
        add("**Evidence**")
        add("")
        add("| URL | Cited | What it has | What we lack |")
        add("| --- | ---: | --- | --- |")
        for item in action.evidence:
            add(
                f"| <{item.url}> | {item.citation_count} | {_cell(item.has, 80)} | {_cell(item.we_lack, 80)} |"
            )
        add("")
        for item in action.evidence:
            add(f"> **{item.title or item.url}**  ")
            for quote_line in textwrap.wrap(item.quote, width=160):
                add(f"> {quote_line}")
            add("")
        if action.cited_urls:
            add("**All cited URLs for this prompt**")
            add("")
            add("| URL | Cites | Title |")
            add("| --- | ---: | --- |")
            for citation in action.cited_urls:
                add(f"| <{citation.url}> | {citation.count} | {_cell(citation.title or '', 70)} |")
            add("")
        add("**Draft**")
        add("")
        add("~~~markdown")
        add(action.draft.strip())
        add("~~~")
        add("")

    add("## What failed or was left out")
    add("")
    if result.skipped:
        add("| Prompt | Reason | Detail |")
        add("| --- | --- | --- |")
        for skip in result.skipped:
            add(f"| {_cell(skip.prompt, 70)} | `{skip.reason}` | {_cell(skip.detail, 100)} |")
    else:
        add("No prompts were skipped.")
    add("")
    if result.crawl_errors:
        add("### Crawl and robots errors")
        add("")
        add("| URL | Reason |")
        add("| --- | --- |")
        for item in result.crawl_errors:
            add(f"| {_cell(item.get('url', ''), 80)} | {_cell(item.get('reason', ''), 120)} |")
        add("")
    add("### Limitations")
    add("")
    for limitation in result.limitations:
        add(f"- {limitation}")
    add("")

    add("## Spend")
    add("")
    add("```json")
    import json

    add(json.dumps(result.spend, indent=2, sort_keys=True))
    add("```")
    add("")
    add("_Nothing in this report was sent, posted, or published. Drafts only._")
    add("")
    return "\n".join(lines)


def render_stdout_summary(result: AnalysisResult) -> str:
    counts = Counter(a.type for a in result.actions)
    parts = [
        f"run={result.run_id}",
        f"actions={len(result.actions)}",
        f"skipped={len(result.skipped)}",
        f"new_page={counts.get('new_page', 0)}",
        f"page_fix={counts.get('page_fix', 0)}",
        f"third_party={counts.get('third_party_listing', 0)}",
        f"phase_spend=${float((result.spend or {}).get('phase_spent_usd', 0.0)):.6f}",
    ]
    return " | ".join(parts)
