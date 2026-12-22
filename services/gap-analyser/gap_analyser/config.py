"""Configuration and environment loading for the gap analyser."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


DEFAULT_LIMITATIONS = [
    "Elmo's baseline runs used the `openai-api` provider through the local gateway, not a live consumer AI UI.",
    "The Jarvislabs DeepSeek endpoint exposes no web-search/grounding tool, so citations are URLs written in model answers, not search-grounded results.",
    "Elmo's baseline mention judge was configured with TYPESAFE_API_KEY=stub for Phase 1; this analyser therefore runs its own independent mention check.",
    "Only pages that permit crawling via robots.txt are used as evidence.",
    "No action is sent, published, or posted. Every action is a draft for human review.",
]


def load_env_file(path: Path) -> dict[str, str]:
    """Parse a simple .env file. Existing process env always wins."""
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        if key:
            values[key] = value
    return values


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return int(raw)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return float(raw)


@dataclass
class Settings:
    root: Path
    config_path: Path
    config: dict[str, Any]
    brand_id: str
    brand_name: str
    brand_domains: list[str]
    brand_aliases: list[str]
    competitors: list[dict[str, Any]]
    sitemap_url: str
    elmo_base_url: str
    elmo_api_key: str
    gateway_url: str
    crawl4ai_url: str
    crawl4ai_token: str
    data_dir: Path
    cache_dir: Path
    output_dir: Path
    max_usd: float
    window_days: int
    max_prompts: int
    max_urls_per_prompt: int
    max_brand_pages: int
    max_crawl_pages: int
    crawl_concurrency: int
    crawl_timeout_s: float
    crawl_cache_ttl_hours: int
    crawl_max_chars: int
    page_timeout_ms: int
    respect_robots: bool
    user_agent: str
    tagging_model: str
    diagnosis_model: str
    tagging_max_tokens: int
    diagnosis_max_tokens: int
    temperature: float
    off_peak: dict[str, Any] = field(default_factory=dict)
    limitations: list[str] = field(default_factory=lambda: list(DEFAULT_LIMITATIONS))
    run_id: str = ""

    @property
    def brand_domain(self) -> str:
        return self.brand_domains[0] if self.brand_domains else ""

    @property
    def base_site(self) -> str:
        return f"https://www.{self.brand_domain}" if self.brand_domain else "https://relativclips.com"

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.output_dir.mkdir(parents=True, exist_ok=True)
        (self.cache_dir / "crawl").mkdir(parents=True, exist_ok=True)
        (self.cache_dir / "robots").mkdir(parents=True, exist_ok=True)

    def public_dict(self) -> dict[str, Any]:
        """A safe view for logs and reports. Never includes API keys or tokens."""
        return {
            "brand_id": self.brand_id,
            "brand_name": self.brand_name,
            "brand_domains": self.brand_domains,
            "elmo_base_url": self.elmo_base_url,
            "gateway_url": self.gateway_url,
            "crawl4ai_url": self.crawl4ai_url,
            "data_dir": str(self.data_dir),
            "max_usd": self.max_usd,
            "window_days": self.window_days,
            "max_prompts": self.max_prompts,
            "max_urls_per_prompt": self.max_urls_per_prompt,
            "max_brand_pages": self.max_brand_pages,
            "max_crawl_pages": self.max_crawl_pages,
            "tagging_model": self.tagging_model,
            "diagnosis_model": self.diagnosis_model,
        }


def _find_config_path(explicit: str | Path | None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    for candidate in (
        os.environ.get("CONFIG_PATH"),
        os.environ.get("GAP_CONFIG_PATH"),
        "/config/config.yaml",
        "config.yaml",
    ):
        if candidate and Path(candidate).exists():
            return Path(candidate).expanduser().resolve()
    return Path("config.yaml").resolve()


def _find_root(config_path: Path) -> Path:
    if config_path.parent.name in {"config", ""} and config_path.name == "config.yaml":
        return config_path.parent.parent if config_path.parent.parent.exists() else Path.cwd()
    return config_path.parent


def load_settings(
    config_path: str | Path | None = None,
    env_path: str | Path | None = None,
) -> Settings:
    cfg_path = _find_config_path(config_path)
    root = _find_root(cfg_path)

    env_file = Path(env_path) if env_path else root / ".env"
    file_env = load_env_file(env_file)
    for key, value in file_env.items():
        os.environ.setdefault(key, value)

    cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    phase2 = cfg.get("phase2") or {}
    crawl = phase2.get("crawl") or {}
    models = phase2.get("models") or {}
    llm = phase2.get("llm") or {}
    brand = cfg.get("brand") or {}
    domains = [str(d).strip() for d in (brand.get("domains") or []) if str(d).strip()]
    if not domains:
        raise SystemExit("config.yaml is missing brand.domains")

    admin_keys = [k.strip() for k in os.environ.get("ADMIN_API_KEYS", "").split(",") if k.strip()]
    elmo_key = os.environ.get("ELMO_API_KEY", "").strip() or (admin_keys[0] if admin_keys else "")
    if not elmo_key:
        raise SystemExit("Set ELMO_API_KEY or ADMIN_API_KEYS in .env")

    data_dir = Path(os.environ.get("GAP_DATA_DIR") or phase2.get("output_dir") or (root / "data" / "gap-analysis"))
    if not data_dir.is_absolute():
        data_dir = (root / data_dir).resolve()

    sitemap_url = (
        brand.get("sitemap")
        or f"https://{domains[0]}/sitemap.xml"
    )

    max_usd = _env_float("GAP_MAX_USD", float(phase2.get("max_usd", 3.0)))
    if max_usd <= 0:
        raise SystemExit("GAP_MAX_USD must be greater than zero")

    return Settings(
        root=root,
        config_path=cfg_path,
        config=cfg,
        brand_id=str(brand.get("id") or "relativ"),
        brand_name=str(brand.get("name") or "RelatiV"),
        brand_domains=domains,
        brand_aliases=[str(x) for x in (brand.get("aliases") or [])],
        competitors=[c for c in (cfg.get("competitors") or []) if isinstance(c, dict)],
        sitemap_url=sitemap_url,
        elmo_base_url=(os.environ.get("ELMO_BASE_URL") or "http://127.0.0.1:1515").rstrip("/"),
        elmo_api_key=elmo_key,
        gateway_url=(os.environ.get("LLM_GATEWAY_URL") or "http://127.0.0.1:8015").rstrip("/"),
        crawl4ai_url=(os.environ.get("CRAWL4AI_URL") or "http://127.0.0.1:11235").rstrip("/"),
        crawl4ai_token=os.environ.get("CRAWL4AI_API_TOKEN", "").strip(),
        data_dir=data_dir,
        cache_dir=data_dir / "cache",
        output_dir=data_dir,
        max_usd=max_usd,
        window_days=_env_int("GAP_WINDOW_DAYS", int(phase2.get("window_days", 7))),
        max_prompts=_env_int("GAP_MAX_PROMPTS", int(phase2.get("max_prompts", 20))),
        max_urls_per_prompt=_env_int("GAP_MAX_URLS_PER_PROMPT", int(phase2.get("max_urls_per_prompt", 3))),
        max_brand_pages=_env_int("GAP_MAX_BRAND_PAGES", int(phase2.get("max_brand_pages", 8))),
        max_crawl_pages=_env_int("GAP_MAX_CRAWL_PAGES", int(phase2.get("max_crawl_pages", 40))),
        crawl_concurrency=_env_int("GAP_CRAWL_CONCURRENCY", int(crawl.get("concurrency", 3))),
        crawl_timeout_s=float(crawl.get("request_timeout_seconds", 90)),
        crawl_cache_ttl_hours=_env_int("GAP_CRAWL_CACHE_TTL_HOURS", int(crawl.get("cache_ttl_hours", 168))),
        crawl_max_chars=_env_int("GAP_CRAWL_MAX_CHARS", int(crawl.get("max_markdown_chars", 60000))),
        page_timeout_ms=_env_int("GAP_PAGE_TIMEOUT_MS", int(crawl.get("page_timeout_ms", 45000))),
        respect_robots=_env_bool("GAP_RESPECT_ROBOTS", bool(crawl.get("respect_robots", True))),
        user_agent=str(crawl.get("user_agent") or "RelatiV-AEO-GapAnalyser/1.0 (+https://relativclips.com)"),
        tagging_model=str(models.get("tagging") or "deepseek-v4.1-flash-1214"),
        diagnosis_model=str(models.get("diagnosis") or "deepseek-v4.1-flash-1214"),
        tagging_max_tokens=int(llm.get("tagging_max_output_tokens", 1200)),
        diagnosis_max_tokens=int(llm.get("diagnosis_max_output_tokens", 4096)),
        temperature=float(llm.get("temperature", 0.2)),
        off_peak=phase2.get("off_peak") or {},
        limitations=[str(x) for x in (phase2.get("limitations") or DEFAULT_LIMITATIONS)],
        run_id=os.environ.get("GAP_RUN_ID", ""),
    )
