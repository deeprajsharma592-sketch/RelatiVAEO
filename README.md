# RelatiV AEO / GEO Gap Analyser (Built on Elmo)

Open-source Answer Engine Optimization (AEO) and Generative Engine Optimization (GEO) stack built on top of [Elmo](https://github.com/elmohq/elmo). It measures where RelatiV is missing from AI answers, crawls the pages AI cites instead, compares them with `relativclips.com`, and produces **draft-only, evidence-backed actions** plus a read-only MCP server for an outreach agent.

Repository: <https://github.com/deeprajsharma592-sketch/RelatiVAEO>

## What is in the stack

| Component | Role |
| --- | --- |
| **Elmo 0.8.2** (`elmohq/elmo-web`, `elmohq/elmo-worker`, PostgreSQL 18) | Tracks prompts, runs, mentions, citations, and analytics. This project never patches Elmo's core. |
| **`llm-gateway`** | OpenAI Responses-compatible gateway to Jarvislabs Token Factory. Defaults to `deepseek-v4.1-flash-1214`, enforces a hard USD spend cap, and extracts verified `url_citation` annotations. |
| **Crawl4AI 0.9.6** (`unclecode/crawl4ai`) | Renders cited pages and RelatiV pages to Markdown. The analyser checks `robots.txt` before every request. |
| **`gap-analyser`** | Phase 2 service. Reads Elmo's public REST API, re-checks mentions independently, crawls evidence, asks DeepSeek for a diagnosis and draft, rejects unsupported evidence, ranks actions, and writes the report. |
| **`gap-analyser` MCP** | Read-only Streamable HTTP MCP server on `127.0.0.1:8025/mcp`. No write, send, publish, or delete tools. |

No Ollama/Phi model is used. Tagging and diagnosis both run on DeepSeek through the local gateway.

## Quick start on a clean machine

### Prerequisites

- Docker Engine 24+ with Docker Compose v2.24+
- Python 3.11+ (only for the local setup/bootstrap scripts)
- A Jarvislabs Token Factory API key

If your user cannot run Docker, use `sudo ./scripts/start.sh ...`, or add the user to the `docker` group once. On a machine whose UID is not 1000 (macOS often uses 501), set `GATEWAY_UID`, `GATEWAY_GID`, `GAP_UID`, and `GAP_GID` in `.env` to `$(id -u)` and `$(id -g)` so the containers can write their bind-mounted ledgers and reports.

### 1. Configure `.env`

```bash
cp .env.example .env
python3 scripts/setup_env.py --key-file /path/to/jarvislabs_key.txt --spend-cap 10.00
```

`setup_env.py` generates the Elmo secrets and a random `CRAWL4AI_API_TOKEN` without printing them. Never commit `.env`.

### 2. Start everything with one command

```bash
./scripts/start.sh --all
```

This starts PostgreSQL, Elmo migrations, `llm-gateway`, Elmo `web` and `worker`, Crawl4AI, and the read-only MCP server, then bootstraps the RelatiV brand, competitors, 20 approved buyer prompts, and runs the Phase 2 analysis.

Other forms:

```bash
./scripts/start.sh --wait      # start the stack and wait for the baseline only
./scripts/start.sh --analyse   # start the stack and run Phase 2, no baseline wait
./scripts/start.sh             # start the stack, bootstrap, no analysis
```

### 3. Open the dashboard

Elmo binds to loopback. From your laptop:

```bash
ssh -N -L 1515:127.0.0.1:1515 relativserver
```

Then open <http://localhost:1515>.

### 4. Read the outputs

```text
data/gap-analysis/
  latest/
    report.md          # ranked Markdown report
    actions.json       # draft-only actions for the outreach agent
    evidence.json      # evidence URLs and crawl status
    run.json           # full run metadata, spend, stats, skips
  runs/<run-id>/...    # immutable copy of every run
```

A run writes actions only when a cited page was successfully crawled and the draft's evidence quote matches that page. If no evidence survives validation, the prompt is skipped and listed under **What failed or was left out** in the report.

## Running Phase 2 again

```bash
# Services already up:
docker compose run --rm gap-run

# Or with the wrapper:
./scripts/start.sh --analyse
```

Useful flags (run them in the gap container so the package and mounts are available):

```bash
docker compose run --rm gap-run gap_analyser.cli analyse --limit-prompts 3
docker compose run --rm gap-run gap_analyser.cli analyse --dry-run
docker compose run --rm gap-run gap_analyser.cli analyse --ignore-off-peak
docker compose run --rm gap-run gap_analyser.cli doctor
docker compose run --rm gap-run gap_analyser.cli verify --path /data/gap-analysis/latest/actions.json
```

`verify` checks the action schema and fetches every evidence URL over HTTP. A run is not considered complete if an evidence URL fails to load.

## Spend cap

- Global gateway cap: `SPEND_CAP_USD` in `.env` (default **$10**). The gateway returns `429` and stops before exceeding it.
- Phase 2 sub-cap: `GAP_MAX_USD` in `.env` / `phase2.max_usd` in `config.yaml` (default **$3**). The analyser checks the gateway budget before every model call, keeps its own persisted ledger, and fails closed if the gateway is unreachable.
- Current state:

```bash
curl -s http://127.0.0.1:8015/budget
```

## Read-only MCP server

The server exposes the latest actions and report to an outreach agent. Tools:

- `list_actions(status?, action_type?, limit?, run_id?)`
- `get_action(action_id, run_id?)`
- `search_actions(query, limit?, run_id?)`
- `get_report(run_id?)`
- `get_run_summary(run_id?)`
- `list_runs()`

There is no tool that writes, sends, publishes, changes status, or deletes anything.

From your laptop, forward the port:

```bash
ssh -N -L 8025:127.0.0.1:8025 relativserver
```

Claude Code:

```bash
claude mcp add --transport http relativ-aeo http://127.0.0.1:8025/mcp
```

Cursor (`.cursor/mcp.json`):

```json
{
  "mcpServers": {
    "relativ-aeo": { "url": "http://127.0.0.1:8025/mcp" }
  }
}
```

OpenCode (`opencode.json`):

```json
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "servers": {
      "relativ-aeo": {
        "type": "remote",
        "url": "http://127.0.0.1:8025/mcp",
        "oauth": false,
        "codemode": false,
        "protocol": "legacy"
      }
    }
  }
}
```

### T3 Code / OpenCode desktop

T3 Code reads the same OpenCode config. The reliable setup is:

1. Keep the SSH tunnel open:

```bash
ssh -N -L 8025:127.0.0.1:8025 relativserver
```

2. Add the server to the global config at `~/.config/opencode/opencode.json` (or a project `opencode.json` if you only want it in this repo), using the `relativ-aeo` block above. `oauth: false` is required because this server has no auth; `protocol: "legacy"` avoids the newer-protocol probe.

3. Open a new T3 Code thread or reload the current one. The tools appear as `relativ_aeo_list_actions`, `relativ_aeo_get_action`, `relativ_aeo_search_actions`, `relativ_aeo_get_report`, `relativ_aeo_get_run_summary`, and `relativ_aeo_list_runs`.

The endpoint is read-only and only bound to loopback on `relativserver`; do not expose port `8025` publicly.

## Tests

```bash
./scripts/test.sh
```

The script creates two isolated virtualenvs (the gateway pins FastAPI/Starlette 0.4x, while the MCP SDK on Python 3.14 wants a newer Starlette) and runs both suites. The tests cover:

- mention detection, including aliases, domains, plurals, and false-positive traps;
- citation normalization, deduplication, filtering, and default-port/tracking-param handling;
- the gateway spend ledger and the Phase 2 budget guard (including fail-closed behavior);
- robots.txt allow/deny/error handling and caching;
- Crawl4AI request/response parsing, fallback payloads, auth, and cache reuse;
- action schema validation, evidence requirements, stable IDs, and artifact writing;
- the read-only MCP server's tools and absence of write/send/publish tools.

## Latest verified run

On 2026-12-22 the live `relativserver` stack produced:

- 20 prompts with baseline runs; **17** missing RelatiV.
- **17 evidence-backed actions**: 15 page fixes and 2 new-page briefs.
- 9 unique cited evidence URLs, all verified HTTP 200/206.
- Phase 2 spend **$0.128144** of the **$3.00** sub-cap (gateway total $0.183648 of $10).
- Read-only MCP endpoint served the same 17 actions over Streamable HTTP.

The run produced no `third_party_listing` action because the sampled answers cited competitor pages, not third-party lists or directories. The report says this explicitly rather than inventing an outreach target.

## Design rules

- **Drafts only.** Nothing is sent, posted, published, or pushed to `main`.
- **Evidence or no action.** Every action must contain at least one cited URL that was crawled successfully and a verbatim quote from that page.
- **Robots-aware.** A disallowed URL is never sent to Crawl4AI. A 401/403/5xx/unreachable `robots.txt` is treated as disallow.
- **No invented claims.** Drafts are checked for money, percentage, and customer-count claims against RelatiV's crawled pages. Unsupported drafts fall back to a safe, fact-limited brief.
- **No fake reviews, no bot posting, no review gating, no invented awards or customer counts.**
- **Elmo stays intact.** All Elmo access is through documented `GET` endpoints. No Elmo tables or core files are modified.

## Known limitations

These are reported in every run's `report.md`:

1. **No live web search in the baseline.** Elmo's Phase 1 runs used the local `openai-api` gateway. Jarvislabs DeepSeek exposes no web-search/grounding tool, so citations are URLs written in model answers, not live search-grounded citations. The gap analysis is only as good as those cited URLs.
2. **The Phase 1 mention judge was the Elmo stub.** `TYPESAFE_API_KEY=stub` was used for the initial baseline. Phase 2 therefore runs its own independent mention detector and does not trust the baseline flag alone. For production-grade Elmo judging, set a real `TYPESAFE_API_KEY` or `OPENROUTER_API_KEY` and re-run the baseline.
3. **Third-party actions need third-party citations.** If the sampled answers cite only competitor homepages, the run produces new-page and page-fix actions, not outreach listings. The report says so instead of inventing a directory.
4. **Robots and bot protection reduce coverage.** Some cited pages are blocked; they are skipped and listed in the report.
5. **Crawl4AI renders pages; it does not log in.** Paywalled, logged-in, or heavily bot-protected pages may not be usable as evidence.

## License

MIT — see [`LICENSE`](./LICENSE). Elmo's upstream MIT notice is kept in the license and in [`THIRD_PARTY_NOTICES.md`](./THIRD_PARTY_NOTICES.md).
