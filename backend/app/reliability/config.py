"""Limits and timeouts of the platform's own protection. Every value has a safe default and an environment override."""

from __future__ import annotations

import os

from pydantic import BaseModel, Field

# seconds a stage may go without ANY sign of progress (a checkpoint, a model/Prometheus/executor call, a verification probe) before it counts as stuck.
# 'approval' is absent on purpose: waiting for a person is bounded by the approval timeout, not by the watchdog.
DEFAULT_STAGE_TIMEOUTS = {
    "diagnosis": 240.0, "planning": 180.0, "multi_planning": 300.0, "simulation": 600.0, "safety": 60.0,
    "recovery": 120.0, "verification": 180.0, "multi_verify": 300.0, "multi_execute": 600.0, "retry_gate": 30.0,
}


class ReliabilityConfig(BaseModel):
    stage_timeout_s: dict[str, float] = Field(default_factory=lambda: dict(DEFAULT_STAGE_TIMEOUTS))
    watch_interval_s: float = Field(5.0, gt=0, le=300)
    max_stuck_cancels: int = Field(2, ge=0, le=10, description="A run the watchdog had to cancel this often is not cancelled again: it ends as needs_attention.")
    max_concurrent_analyses: int = Field(4, ge=1, le=64)
    max_per_system: int = Field(3, ge=1, le=64, description="One system's incidents can never use more than this many analysis slots.")
    max_queue: int = Field(100, ge=0, le=10000, description="Deferred analyses kept in memory; beyond it new ones are rejected (the incident stays open in the database and is retried).")
    max_concurrent_llm: int = Field(3, ge=1, le=64)
    max_concurrent_recoveries: int = Field(2, ge=1, le=16)
    recovery_slot_wait_s: float = Field(30.0, gt=0, le=600)
    breaker_failures: int = Field(3, ge=1, le=50, description="Consecutive failures that open a dependency's circuit breaker.")
    breaker_cooldown_s: float = Field(30.0, gt=0, le=3600)
    breaker_max_cooldown_s: float = Field(300.0, gt=0, le=86400)
    probe_timeout_s: float = Field(1.5, gt=0, le=30)
    health_cache_s: float = Field(4.0, ge=0, le=60)
    slow_db_s: float = Field(1.0, gt=0, le=60)

    @classmethod
    def from_env(cls) -> "ReliabilityConfig":
        env = {
            "max_concurrent_analyses": "FAULTPROOF_MAX_CONCURRENT_ANALYSES", "max_per_system": "FAULTPROOF_MAX_PER_SYSTEM", "max_queue": "FAULTPROOF_MAX_QUEUE",
            "max_concurrent_llm": "FAULTPROOF_MAX_CONCURRENT_LLM", "max_concurrent_recoveries": "FAULTPROOF_MAX_CONCURRENT_RECOVERIES",
            "watch_interval_s": "FAULTPROOF_WATCH_INTERVAL_S", "breaker_failures": "FAULTPROOF_BREAKER_FAILURES", "breaker_cooldown_s": "FAULTPROOF_BREAKER_COOLDOWN_S",
        }
        values = {k: float(v) if k.endswith("_s") else int(v) for k, name in env.items() if (v := os.getenv(name))}
        timeouts = dict(DEFAULT_STAGE_TIMEOUTS)
        for stage in timeouts:
            if v := os.getenv(f"FAULTPROOF_STAGE_TIMEOUT_{stage.upper()}_S"):
                timeouts[stage] = float(v)
        return cls(stage_timeout_s=timeouts, **values)
