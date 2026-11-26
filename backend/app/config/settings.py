"""Runtime settings, read from environment variables (and ``.env`` at the repo root)."""

from __future__ import annotations

import os
from dataclasses import dataclass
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
    http_timeout_s: float
    cors_origins: tuple[str, ...]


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
        http_timeout_s=float(os.getenv("FAULTPROOF_HTTP_TIMEOUT_S", "2.0")),
        cors_origins=("http://localhost:5173", "http://127.0.0.1:5173"),
    )
