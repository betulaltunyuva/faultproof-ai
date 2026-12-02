"""Runtime settings, read from environment variables (and ``.env`` at the repo root)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

REPO_ROOT = Path(__file__).resolve().parents[3]


@dataclass(frozen=True)
class Settings:
    systems_dir: Path
    db_path: Path
    llm_provider: str
    llm_model: str
    llm_api_key: str = field(repr=False)  # never printed or logged
    http_timeout_s: float
    cors_origins: tuple[str, ...]
    executor_url: str | None = None  # recovery-executor; unset = analysis only, no recovery
    chaos_lab_enabled: bool = False  # the lab may start faults only when this is switched on
    chaos_lab_token: str | None = field(default=None, repr=False)  # optional shared secret for the lab's write endpoints
    scenarios_dir: Path = REPO_ROOT / "experiments" / "scenarios"
    lab_scenarios_dir: Path = REPO_ROOT / "experiments" / "lab_scenarios"
    llm_max_rpm: int | None = None  # client-side request budget per minute (None = unlimited)
    llm_price_in_per_1m: float | None = None
    llm_price_out_per_1m: float | None = None
    memory_enabled: bool = True
    memory_db_path: Path | None = None  # separate file for incident memory (experiments keep it across runs)
    approver_token: str | None = field(default=None, repr=False)  # optional shared secret for approving/rejecting recoveries
    toxiproxy_url: str | None = None  # Toxiproxy API of the isolated chaos test network


@lru_cache
def get_settings() -> Settings:
    load_dotenv(REPO_ROOT / ".env")
    systems_dir = os.getenv("FAULTPROOF_SYSTEMS_DIR") or str(REPO_ROOT / "systems")
    db_path = os.getenv("FAULTPROOF_DB_PATH") or str(REPO_ROOT / "faultproof.db")
    return Settings(
        systems_dir=Path(systems_dir),
        db_path=Path(db_path),
        llm_provider=os.getenv("LLM_PROVIDER", "mock"),
        llm_model=os.getenv("LLM_MODEL", ""),
        llm_api_key=os.getenv("LLM_API_KEY", ""),
        executor_url=(os.getenv("FAULTPROOF_EXECUTOR_URL") or "").rstrip("/") or None,
        chaos_lab_enabled=os.getenv("FAULTPROOF_CHAOS_LAB", "").lower() in ("1", "true", "yes"),
        llm_max_rpm=int(os.getenv("LLM_MAX_RPM") or 0) or None,
        llm_price_in_per_1m=float(os.getenv("LLM_PRICE_IN_PER_1M")) if os.getenv("LLM_PRICE_IN_PER_1M") else None,
        llm_price_out_per_1m=float(os.getenv("LLM_PRICE_OUT_PER_1M")) if os.getenv("LLM_PRICE_OUT_PER_1M") else None,
        memory_enabled=os.getenv("FAULTPROOF_MEMORY", "1").lower() not in ("0", "false", "no"),
        memory_db_path=Path(os.environ["FAULTPROOF_MEMORY_DB"]) if os.getenv("FAULTPROOF_MEMORY_DB") else None,
        approver_token=os.getenv("FAULTPROOF_APPROVER_TOKEN") or None,
        chaos_lab_token=os.getenv("FAULTPROOF_LAB_TOKEN") or None,
        toxiproxy_url=(os.getenv("FAULTPROOF_TOXIPROXY_URL") or "").rstrip("/") or None,
        http_timeout_s=float(os.getenv("FAULTPROOF_HTTP_TIMEOUT_S", "2.0")),
        cors_origins=("http://localhost:5173", "http://127.0.0.1:5173"),
    )
