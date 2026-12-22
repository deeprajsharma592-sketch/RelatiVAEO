"""Command-line entry points for the gap analyser."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import httpx

from .actions import load_actions, validate_actions_file
from .analyse import AnalysisOptions, GapAnalyser
from .budget import BudgetGuard
from .config import Settings, load_settings
from .crawl import Crawler
from .elmo import ElmoClient
from .llm import LLMClient


def _off_peak_allows(settings: Settings, now: datetime | None = None) -> tuple[bool, str]:
    cfg = settings.off_peak or {}
    if not cfg.get("enabled"):
        return True, "off-peak gate disabled"
    now = now or datetime.now(timezone.utc)
    start = int(cfg.get("start_hour_utc", 1))
    end = int(cfg.get("end_hour_utc", 6))
    hour = now.astimezone(timezone.utc).hour
    if start <= end:
        allowed = start <= hour < end
    else:
        allowed = hour >= start or hour < end
    window = f"{start:02d}:00–{end:02d}:00 UTC"
    return allowed, f"off-peak window {window}; now {hour:02d}:00 UTC"


async def _build(settings: Settings) -> tuple[ElmoClient, Crawler, LLMClient, BudgetGuard]:
    budget = BudgetGuard(
        gateway_url=settings.gateway_url,
        phase_cap_usd=settings.max_usd,
        ledger_path=settings.data_dir / "spend_ledger.json",
        input_rate_per_million=float(
            ((settings.config.get("spend_cap") or {}).get("model_pricing_per_million") or {})
            .get(settings.diagnosis_model, {})
            .get("input", 0.07)
        ),
        output_rate_per_million=float(
            ((settings.config.get("spend_cap") or {}).get("model_pricing_per_million") or {})
            .get(settings.diagnosis_model, {})
            .get("output", 0.49)
        ),
    )
    elmo = ElmoClient(settings.elmo_base_url, settings.elmo_api_key, settings.brand_id)
    crawler = Crawler(settings)
    llm = LLMClient(
        settings.gateway_url,
        budget,
        settings.diagnosis_model,
        tagging_model=settings.tagging_model,
    )
    return elmo, crawler, llm, budget


async def cmd_analyse(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    if args.out:
        settings.data_dir = Path(args.out).expanduser().resolve()
        settings.cache_dir = settings.data_dir / "cache"
        settings.output_dir = settings.data_dir
    settings.ensure_dirs()

    allowed, why = _off_peak_allows(settings)
    if not allowed and not args.ignore_off_peak:
        print(f"[gap] refusing to run outside off-peak hours: {why}", file=sys.stderr)
        print("[gap] pass --ignore-off-peak for a small verification run, or schedule the batch.", file=sys.stderr)
        return 2

    elmo, crawler, llm, budget = await _build(settings)
    analyser = GapAnalyser(
        settings,
        elmo,
        crawler,
        llm,
        budget,
        run_id=args.run_id,
    )
    try:
        result = await analyser.run(
            AnalysisOptions(
                limit_prompts=args.limit_prompts,
                prompt_ids=set(args.prompt_id or []) or None,
                dry_run=args.dry_run,
                no_llm=args.no_llm,
                ignore_off_peak=args.ignore_off_peak,
            )
        )
    finally:
        await elmo.close()
        await crawler.close()
        await llm.close()
        await budget.close()

    if args.dry_run:
        return 0
    print(f"[gap] report: {settings.output_dir / 'latest' / 'report.md'}", flush=True)
    return 0 if result.actions else 2


async def cmd_verify(args: argparse.Namespace) -> int:
    path = Path(args.path).expanduser().resolve()
    if path.is_dir():
        path = path / "actions.json"
    errors = validate_actions_file(path)
    if errors:
        print("[gap] schema errors:", file=sys.stderr)
        for error in errors:
            print(f"  - {error}", file=sys.stderr)
        return 1
    payload = load_actions(path)
    urls: list[str] = []
    for action in payload.get("actions") or []:
        for item in action.get("evidence") or []:
            url = str(item.get("url") or "")
            if url and url not in urls:
                urls.append(url)
    if not urls:
        print("[gap] no evidence URLs to verify", file=sys.stderr)
        return 1

    headers = {"User-Agent": "RelatiV-AEO-GapAnalyser/1.0 (+https://relativclips.com)", "Range": "bytes=0-512"}
    failures = 0
    async with httpx.AsyncClient(timeout=args.timeout, follow_redirects=True) as client:
        for url in urls:
            try:
                response = await client.get(url, headers=headers)
                if response.status_code == 405:
                    response = await client.head(url, headers=headers)
                ok = response.status_code < 400
            except httpx.HTTPError as exc:
                ok = False
                response = None
                print(f"[gap] {url} -> ERROR {type(exc).__name__}: {exc}", file=sys.stderr)
            if not ok:
                failures += 1
                code = response.status_code if response is not None else "ERR"
                print(f"[gap] {url} -> HTTP {code} (FAIL)", file=sys.stderr)
            else:
                print(f"[gap] {url} -> HTTP {response.status_code} (OK)")
    print(f"[gap] verified {len(urls)} evidence URLs, {failures} failed", file=sys.stderr)
    return 0 if failures == 0 else 1


async def cmd_doctor(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    checks: list[tuple[str, bool, str]] = []
    async with httpx.AsyncClient(timeout=10.0, follow_redirects=True) as client:
        try:
            response = await client.get(f"{settings.elmo_base_url}/api/health")
            checks.append(("elmo", response.status_code < 400, f"HTTP {response.status_code}"))
        except httpx.HTTPError as exc:
            checks.append(("elmo", False, str(exc)))
        try:
            response = await client.get(f"{settings.gateway_url}/health")
            checks.append(("gateway", response.status_code < 400, response.text[:200]))
        except httpx.HTTPError as exc:
            checks.append(("gateway", False, str(exc)))
        try:
            headers = {}
            if settings.crawl4ai_token:
                headers["Authorization"] = f"Bearer {settings.crawl4ai_token}"
            response = await client.get(f"{settings.crawl4ai_url}/health", headers=headers)
            checks.append(("crawl4ai", response.status_code < 400, f"HTTP {response.status_code} {response.text[:120]}"))
        except httpx.HTTPError as exc:
            checks.append(("crawl4ai", False, str(exc)))
    for name, ok, detail in checks:
        print(f"[gap] {name}: {'OK' if ok else 'FAIL'} — {detail}")
    print(json.dumps(settings.public_dict(), indent=2))
    return 0 if all(ok for _, ok, _ in checks) else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="gap-analyser", description="RelatiV AEO/GEO gap analyser")
    sub = parser.add_subparsers(dest="command", required=True)

    analyse = sub.add_parser("analyse", help="Run the gap analysis and write draft actions")
    analyse.add_argument("--config", default=None)
    analyse.add_argument("--limit-prompts", type=int, default=None)
    analyse.add_argument("--prompt-id", action="append", default=None)
    analyse.add_argument("--run-id", default=None)
    analyse.add_argument("--out", default=None, help="Override the output data directory")
    analyse.add_argument("--dry-run", action="store_true", help="Fetch Elmo data only; no crawl or LLM calls")
    analyse.add_argument("--no-llm", action="store_true", help="Do not call DeepSeek")
    analyse.add_argument("--ignore-off-peak", action="store_true")
    analyse.set_defaults(func=cmd_analyse)

    verify = sub.add_parser("verify", help="Validate actions.json and check every evidence URL")
    verify.add_argument("--path", default="data/gap-analysis/latest/actions.json")
    verify.add_argument("--timeout", type=float, default=15.0)
    verify.set_defaults(func=cmd_verify)

    doctor = sub.add_parser("doctor", help="Check Elmo, gateway, and Crawl4AI health")
    doctor.add_argument("--config", default=None)
    doctor.set_defaults(func=cmd_doctor)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return asyncio.run(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
