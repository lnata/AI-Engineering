"""Runtime settings. Secrets stay in the environment, never in source."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from dotenv import load_dotenv

from src.config import ROOT

PROMPT_VERSION = "agent-v1"
PRICE_DATE = "2026-12-06"
# Same public gpt-4o-mini tariff the HW3 report already uses to price recorded tokens.
INPUT_USD_PER_MTOK = 0.15
OUTPUT_USD_PER_MTOK = 0.60


@dataclass
class Settings:
    api_keys: set[str] = field(default_factory=lambda: {"dev-key"})
    redis_url: str | None = None
    rate_limit_per_minute: int = 30
    daily_token_budget: int = 200_000
    cache_ttl_sec: int = 3600
    prompt_version: str = PROMPT_VERSION
    model_name: str = "scripted-react-v1"
    llm_mode: str = "scripted"
    context_diet: bool = True
    alert_block_threshold: int = 3
    alert_window_sec: int = 300
    runtime_dir: str = "data/hw4/runtime"
    http_base_url: str = ""
    http_api_key: str = ""
    http_model: str = "gpt-4o-mini"


def load_settings() -> Settings:
    load_dotenv(ROOT / ".env")
    keys = [item.strip() for item in os.getenv("HW4_API_KEYS", "dev-key").split(",") if item.strip()]
    redis_url = os.getenv("REDIS_URL", "").strip()
    if os.getenv("HW4_REDIS", "").strip() == "memory":
        redis_url = ""
    return Settings(
        api_keys=set(keys) or {"dev-key"},
        redis_url=redis_url or None,
        rate_limit_per_minute=int(os.getenv("HW4_RATE_LIMIT_PER_MINUTE", "30")),
        daily_token_budget=int(os.getenv("HW4_DAILY_TOKEN_BUDGET", "200000")),
        cache_ttl_sec=int(os.getenv("HW4_CACHE_TTL_SEC", "3600")),
        prompt_version=os.getenv("HW4_PROMPT_VERSION", PROMPT_VERSION),
        model_name=os.getenv("HW4_MODEL", "scripted-react-v1"),
        llm_mode=os.getenv("HW4_LLM", "scripted").strip().lower(),
        context_diet=os.getenv("HW4_CONTEXT_DIET", "1").strip() not in {"0", "false", "no"},
        alert_block_threshold=int(os.getenv("HW4_ALERT_BLOCKS", "3")),
        alert_window_sec=int(os.getenv("HW4_ALERT_WINDOW_SEC", "300")),
        http_base_url=os.getenv("HW4_LLM_BASE_URL", "").strip(),
        http_api_key=os.getenv("HW4_LLM_API_KEY", "").strip(),
        http_model=os.getenv("HW4_LLM_MODEL", "gpt-4o-mini").strip(),
    )
