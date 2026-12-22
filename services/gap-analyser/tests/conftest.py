"""Shared pytest fixtures for the gap analyser."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from gap_analyser.config import Settings  # noqa: E402


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    data_dir = tmp_path / "data"
    return Settings(
        root=tmp_path,
        config_path=tmp_path / "config.yaml",
        config={
            "spend_cap": {
                "model_pricing_per_million": {
                    "deepseek-v4.1-flash-1214": {"input": 0.07, "cached_input": 0.003, "output": 0.49}
                }
            }
        },
        brand_id="relativ",
        brand_name="RelatiV",
        brand_domains=["relativclips.com"],
        brand_aliases=["RelatiV Clips", "RelatiV AI"],
        competitors=[
            {"name": "Opus Clip", "aliases": ["OpusClip", "Opus.pro"], "domains": ["opus.pro"]},
            {"name": "Vizard", "aliases": ["Vizard.ai"], "domains": ["vizard.ai"]},
            {"name": "Klap", "aliases": ["Klap.app"], "domains": ["klap.app"]},
        ],
        sitemap_url="https://relativclips.com/sitemap.xml",
        elmo_base_url="http://elmo.test",
        elmo_api_key="test-key",
        gateway_url="http://gateway.test",
        crawl4ai_url="http://crawl.test",
        crawl4ai_token="test-token",
        data_dir=data_dir,
        cache_dir=data_dir / "cache",
        output_dir=data_dir,
        max_usd=1.0,
        window_days=7,
        max_prompts=20,
        max_urls_per_prompt=3,
        max_brand_pages=8,
        max_crawl_pages=40,
        crawl_concurrency=2,
        crawl_timeout_s=10.0,
        crawl_cache_ttl_hours=1,
        crawl_max_chars=10_000,
        page_timeout_ms=1000,
        respect_robots=True,
        user_agent="RelatiV-TestBot/1.0",
        tagging_model="deepseek-v4.1-flash-1214",
        diagnosis_model="deepseek-v4.1-flash-1214",
        tagging_max_tokens=200,
        diagnosis_max_tokens=500,
        temperature=0.0,
        off_peak={"enabled": False, "start_hour_utc": 1, "end_hour_utc": 6},
    )
