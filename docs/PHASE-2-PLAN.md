# Phase 2 Plan — Evidence-Backed Gap Analyser

## Objective

For every approved buyer prompt where RelatiV is missing from AI answers, produce one ranked, evidence-backed action that a human or outreach agent can review. No action is sent or published.

## Architecture

```text
Elmo REST API (read-only)
  prompts, prompt-performance, prompt snapshot, runs, citations
        |
        v
gap-analyser
  mention re-check -> brand extraction -> citation selection
        |
        +--> robots.txt policy --> Crawl4AI 0.9.6 --> cited pages + relativclips.com pages
        |                                             |
        |                                             v
        +--> DeepSeek (tagging, diagnosis, draft) <--- page facts
        |
        v
data/gap-analysis/latest/
  report.md, actions.json, evidence.json, run.json
        |
        v
read-only MCP server :8025/mcp
```

## Workstreams

1. **Elmo read layer**
   - Read prompts, prompt-performance, prompt snapshots, runs, run details.
   - Required window parameters and pagination handled once.
   - No writes, no core patches.

2. **Independent mention check**
   - Whole-word names/aliases and exact domains.
   - Mask URLs before name matching so slugs do not create false positives.
   - Treat a bare domain or domain link as a mention.
   - Skip a prompt if RelatiV is found locally even when Elmo's stub judge missed it.

3. **Evidence crawler**
   - Check robots.txt before every URL; fail closed on 401/403/5xx/unreachable.
   - Per-domain crawl delay; max concurrency; cache with TTL.
   - Crawl up to 3 cited URLs per prompt and up to 8 RelatiV pages.
   - Record HTTP status, final URL, title, metadata, headings, word count, and Markdown.

4. **Diagnosis and drafts**
   - Tagging: DeepSeek extracts untracked brands from sampled answers.
   - Diagnosis: DeepSeek receives the prompt, brands, cited page excerpts, RelatiV pages, and facts.
   - Evidence validation: every evidence URL must be in the crawled set; every quote must appear in the page text.
   - Action types: `new_page`, `page_fix`, `third_party_listing`.
   - Fact guard rejects unsupported money/percentage/customer-count claims and falls back to a safe brief.

5. **Outputs and MCP**
   - Ranked `report.md`.
   - `actions.json` with `id`, `prompt`, `type`, `target_url`, `evidence`, `draft`, `status: draft`.
   - `evidence.json` with crawl status.
   - Read-only MCP tools only.

6. **Spend control**
   - Gateway hard cap (global) + Phase 2 sub-cap.
   - Budget checked before every model call, persisted local ledger, fail closed when unavailable.
   - Stop early and report the stop reason.

## Test matrix

| Area | Cases |
| --- | --- |
| Mention detection | aliases, domains, plurals, URL-slug false positives, `notrelativclips.com`, `relativclips.com.evil.com` |
| Citation parsing | canonicalization, `www`, fragments, tracking params, default ports, malformed/private/local URLs, dedupe/count aggregation |
| Spend cap | global cap, Phase 2 cap, estimated-call guard, persisted delta, fail-closed fetch |
| Action output | required fields, draft-only status, evidence URL in crawled set, quote present, stable IDs, artifact writing, schema validation |
| Robots | allow, disallow, wildcard, user-agent-specific, 404, 401/403, 5xx, network error, cache |
| Crawl4AI | full payload, 422 fallback, auth, realistic response, markdown variants, cache, robots block, error result |
| MCP | list/get/search/report/summary/runs, unknown id, no write tools |
| Pipeline | fake Elmo + fake crawler + fake LLM -> one valid action; missing evidence -> skip; brand detected locally -> skip; spend stop -> partial run |

## Deployment steps

1. Copy `services/gap-analyser`, `config.yaml`, `docker-compose.yml`, scripts, README, notices to `relativserver`.
2. Add `CRAWL4AI_API_TOKEN`, `GAP_MAX_USD`, `CRAWL4AI_PORT`, `GAP_MCP_PORT` to the server `.env` without printing secrets.
3. `sudo docker compose build gap-analyser`.
4. `sudo docker compose up -d crawl4ai gap-analyser`.
5. `sudo docker compose run --rm gap-run analyse`.
6. `python -m gap_analyser.cli verify --path data/gap-analysis/latest/actions.json`.
7. Inspect `report.md`; confirm every action has a working evidence URL.
8. Leave `main` untouched; work on branch `phase-2-gap-analyser`.

## Risks and mitigations

| Risk | Mitigation |
| --- | --- |
| Stub Elmo judge misses/false positives | Independent local mention detector; skip if either source finds RelatiV |
| No web-search grounding | Report limitation prominently; base actions on crawled cited URLs only |
| Hallucinated evidence | URL must be in crawled set; quote must be verbatim; reject otherwise |
| Invented RelatiV claims | Facts block from crawled RelatiV pages; numeric claim guard; safe fallback draft |
| Robots/bot blocking | Fail closed; skip and list in report |
| Spend overrun | Gateway cap + Phase 2 ledger + pre-call estimate; fail closed |
| Existing server services | New ports only on loopback; do not touch existing containers; no system packages |

## Verification result (2026-12-22, relativserver)

- 20 prompts, 300 baseline runs, 17 prompts missing RelatiV.
- 17 actions produced: 15 `page_fix`, 2 `new_page`, 0 `third_party_listing`.
- 9 unique evidence URLs; `gap_analyser.cli verify` returned HTTP 200/206 for all 9.
- Phase 2 spend $0.128144 of $3.00; gateway total $0.183648 of $10.
- MCP server served the 17 actions and the report over `http://127.0.0.1:8025/mcp`.
- Why no third-party actions: the sampled citations were competitor homepages, not lists/directories. The report records this instead of fabricating a target.
- Two issues found and fixed during the real run: canonical `www` redirects (308) needed to count as content-bearing pages, and the gateway bind mount needed a host UID so its spend ledger stayed writable after a container recreate.

## Done criteria mapping

- One command starts everything: `./scripts/start.sh --all`.
- README works clean: prerequisites, `.env`, one command, test command.
- Tests cover mention detection, citation parsing, spend cap, action output: dedicated test files.
- Real run produces report where every action has a working evidence URL: `gap-analyser verify` checks each one.
- Plainly report failures/omissions: `skipped`, `crawl_errors`, `limitations` in `actions.json` and `report.md`.
