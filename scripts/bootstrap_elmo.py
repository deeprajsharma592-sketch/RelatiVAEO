#!/usr/bin/env python3
"""Bootstrap self-hosted Elmo with RelatiV, competitors, and the 20 buyer prompts."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml


def load_dotenv(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if not path.exists():
        return env
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def http_json(
    method: str,
    url: str,
    token: str | None = None,
    payload: dict[str, Any] | None = None,
    timeout: int = 20,
) -> tuple[int, Any]:
    cmd = ["curl", "-sS", "-m", str(timeout), "-w", "\n%{http_code}", "-X", method]
    stdin_cfg = ""
    if token:
        cmd.extend(["-K", "-"])
        stdin_cfg = f'header = "Authorization: Bearer {token}"\n'
    if payload is not None:
        cmd.extend(["-H", "Content-Type: application/json", "-d", json.dumps(payload)])
    cmd.append(url)

    res = subprocess.run(cmd, input=stdin_cfg, text=True, capture_output=True)
    if res.returncode != 0:
        raise RuntimeError(f"curl failed for {url}: {res.stderr.strip()}")
    body, _, code_str = res.stdout.rpartition("\n")
    status = int(code_str.strip())
    parsed = None
    if body.strip():
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            parsed = body
    return status, parsed


def wait_for_health(base_url: str, gateway_url: str, timeout_s: int = 180) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            s1, _ = http_json("GET", f"{base_url}/api/health", timeout=5)
            s2, _ = http_json("GET", f"{gateway_url}/health", timeout=5)
            if s1 == 200 and s2 == 200:
                return
        except Exception:
            pass
        time.sleep(3)
    raise TimeoutError(f"Services did not become healthy within {timeout_s}s")


def ensure_default_org(base_url: str, admin_key: str, env: dict[str, str]) -> str | None:
    status, orgs = http_json("GET", f"{base_url}/api/v1/organizations", token=admin_key)
    if status == 200 and isinstance(orgs, dict):
        for org in orgs.get("data", []):
            if org.get("id") == "default":
                return "default"

    email = env.get("ELMO_LOGIN_EMAIL", "deepraj@relativclips.com")
    password = env.get("ELMO_LOGIN_PASSWORD")
    if not password:
        return None

    status, res = http_json(
        "POST",
        f"{base_url}/api/auth/sign-up/email",
        payload={"name": "Deepraj Sharma", "email": email, "password": password},
    )
    if status in (200, 201):
        print("Provisioned local Elmo dashboard account and default organization.")
        return "default"

    # Re-check organizations in case account was already created earlier.
    status2, orgs2 = http_json("GET", f"{base_url}/api/v1/organizations", token=admin_key)
    if status2 == 200 and isinstance(orgs2, dict):
        for org in orgs2.get("data", []):
            if org.get("id") == "default":
                return "default"
    return None


def ensure_brand(base_url: str, admin_key: str, cfg: dict[str, Any], org_id: str | None) -> str:
    brand_cfg = cfg["brand"]
    brand_id = brand_cfg["id"]
    status, _ = http_json("GET", f"{base_url}/api/v1/brands/{brand_id}", token=admin_key)
    if status == 200:
        print(f"Brand '{brand_id}' already exists.")
        return brand_id

    payload: dict[str, Any] = {
        "id": brand_id,
        "name": brand_cfg["name"],
        "domains": brand_cfg["domains"],
        "aliases": brand_cfg.get("aliases", []),
        "competitors": cfg.get("competitors", []),
        "country": brand_cfg.get("country", "US"),
        "language": brand_cfg.get("language", "en"),
    }
    if org_id:
        payload["organizationId"] = org_id

    status, body = http_json("POST", f"{base_url}/api/v1/brands", token=admin_key, payload=payload)
    if status not in (200, 201):
        raise RuntimeError(f"Failed to create brand ({status}): {body}")
    print(f"Created brand '{brand_id}' with {len(cfg.get('competitors', []))} competitors.")
    return brand_id


def ensure_prompts(
    base_url: str,
    admin_key: str,
    brand_id: str,
    cfg: dict[str, Any],
    limit_prompts: int | None = None,
) -> list[dict[str, Any]]:
    status, existing = http_json(
        "GET", f"{base_url}/api/v1/prompts?brandId={brand_id}&limit=100", token=admin_key
    )
    if status != 200:
        raise RuntimeError(f"Failed to list prompts ({status}): {existing}")

    existing_rows = existing.get("data", [])
    existing_values = {row["value"].strip().lower() for row in existing_rows}

    prompts_to_ensure = cfg.get("prompts", [])
    if limit_prompts is not None:
        prompts_to_ensure = prompts_to_ensure[:limit_prompts]

    created = 0
    for p in prompts_to_ensure:
        value = p["value"].strip()
        if value.lower() in existing_values:
            continue
        payload = {
            "brandId": brand_id,
            "value": value,
            "tags": p.get("tags", []),
            "country": p.get("country"),
        }
        st, resp = http_json("POST", f"{base_url}/api/v1/prompts", token=admin_key, payload=payload)
        if st not in (200, 201):
            raise RuntimeError(f"Failed to create prompt '{value}' ({st}): {resp}")
        existing_rows.append(resp)
        created += 1

    print(f"Prompts ready for '{brand_id}': {len(existing_rows)} total ({created} newly added).")
    return existing_rows


def wait_for_baseline(
    base_url: str,
    gateway_url: str,
    admin_key: str,
    brand_id: str,
    expected_prompts: int,
    expected_runs_per_prompt: int,
    timeout_s: int = 900,
) -> None:
    expected_total = expected_prompts * expected_runs_per_prompt
    deadline = time.monotonic() + timeout_s
    last_print = 0.0

    while time.monotonic() < deadline:
        now = datetime.now(timezone.utc)
        start = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        end = (now + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

        st, perf = http_json(
            "GET",
            f"{base_url}/api/v1/brands/{brand_id}/prompt-performance?start={start}&end={end}",
            token=admin_key,
        )
        _, budget = http_json("GET", f"{gateway_url}/budget", timeout=5)
        if st == 200 and isinstance(perf, dict):
            rows = perf.get("data", [])
            completed_runs = sum(r.get("totalRuns", 0) for r in rows)
            done_prompts = sum(1 for r in rows if r.get("totalRuns", 0) >= expected_runs_per_prompt)
            if time.monotonic() - last_print >= 15 or completed_runs >= expected_total:
                spent = (budget or {}).get("spent_usd", 0.0)
                print(
                    f"Baseline progress: {completed_runs}/{expected_total} judged runs "
                    f"({done_prompts}/{expected_prompts} prompts complete) | spend: ${spent:.4f}"
                )
                last_print = time.monotonic()
            if completed_runs >= expected_total and done_prompts >= expected_prompts:
                return
        time.sleep(5)

    print("Reached wait timeout before all baseline runs completed; check `docker compose logs -f worker`.")


def print_summary(base_url: str, gateway_url: str, admin_key: str, brand_id: str) -> None:
    now = datetime.now(timezone.utc)
    start = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    end = (now + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")

    _, analytics = http_json(
        "GET",
        f"{base_url}/api/v1/brands/{brand_id}/analytics?start={start}&end={end}",
        token=admin_key,
    )
    _, urls = http_json(
        "GET",
        f"{base_url}/api/v1/brands/{brand_id}/citations/urls?start={start}&end={end}&limit=20",
        token=admin_key,
    )
    _, budget = http_json("GET", f"{gateway_url}/budget")

    print("\n=== Phase 1 Baseline Summary ===")
    print(json.dumps({"analytics": analytics, "top_citations": urls, "budget": budget}, indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description="Bootstrap Elmo brand and prompts.")
    parser.add_argument("--config", default="config.yaml")
    parser.add_argument("--env", default=".env")
    parser.add_argument("--wait", action="store_true", help="Wait for baseline runs to finish")
    parser.add_argument("--summary-only", action="store_true", help="Print current baseline summary")
    parser.add_argument("--limit-prompts", type=int, default=None, help="Only ensure the first N prompts")
    args = parser.parse_args()

    env = load_dotenv(Path(args.env))
    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))

    port = env.get("ELMO_PORT", "1515")
    gw_port = env.get("LLM_GATEWAY_PORT", "8015")
    base_url = f"http://127.0.0.1:{port}"
    gateway_url = f"http://127.0.0.1:{gw_port}"

    admin_keys = [k.strip() for k in env.get("ADMIN_API_KEYS", "").split(",") if k.strip()]
    if not admin_keys:
        raise SystemExit("ADMIN_API_KEYS is missing from .env")
    admin_key = admin_keys[0]
    brand_id = cfg["brand"]["id"]

    if args.summary_only:
        print_summary(base_url, gateway_url, admin_key, brand_id)
        return

    print("Waiting for Elmo and llm-gateway health checks...")
    wait_for_health(base_url, gateway_url)
    org_id = ensure_default_org(base_url, admin_key, env)
    ensure_brand(base_url, admin_key, cfg, org_id)
    prompts_list = ensure_prompts(base_url, admin_key, brand_id, cfg, limit_prompts=args.limit_prompts)

    if args.wait:
        targets_count = len([t for t in env.get("SCRAPE_TARGETS", "").split(",") if t.strip()])
        runs_per_prompt = int(env.get("RUNS_PER_PROMPT", "5")) * max(1, targets_count)
        wait_for_baseline(
            base_url,
            gateway_url,
            admin_key,
            brand_id,
            expected_prompts=len(prompts_list),
            expected_runs_per_prompt=runs_per_prompt,
        )
        print_summary(base_url, gateway_url, admin_key, brand_id)


if __name__ == "__main__":
    main()
