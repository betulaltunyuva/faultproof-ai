"""Chaos Lab data models: allowed scenarios, experiments, events and the result report."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

FaultType = Literal["stop_container", "chaos", "network"]
ExperimentStatus = Literal["running", "completed", "stopped", "failed", "interrupted"]
# What happened to the incident: the lab reports these separately.
Outcome = Literal[
    "recovered",  # recovery executed and verification passed
    "recovery_failed",  # recovery ran (or crashed) but the system was not verified healthy
    "blocked_by_safety",  # Safety rejected the proposed action
    "analysis_failed",  # Diagnosis/Planning could not produce a usable result
    "not_detected",  # no alarm opened in time
    "timed_out",  # an alarm opened but the agents did not finish in time
    "stopped",  # the operator stopped the experiment
    "partially_recovered",  # some faults were repaired and verified by the agents, others were not
    "needs_attention",  # no safe automatic action was possible for (some of) the faults
    "inconclusive",  # not enough evidence to verify
    "unknown",
]
STAGES = ("monitoring", "diagnosis", "planning", "safety", "recovery", "verification")


class LabFault(BaseModel):
    """One fault the lab may start. Only these three kinds exist; nothing else can be executed."""

    type: FaultType
    container: str | None = None  # stop_container
    service_url: str | None = None  # chaos
    error_rate: float = Field(0.0, ge=0, le=1)
    latency_ms: int = Field(0, ge=0, le=60_000)
    proxy: str | None = None  # network: name of a Toxiproxy proxy (isolated Docker test network only)
    toxic: Literal["latency", "timeout", "reset_peer"] | None = None
    delay_s: int = Field(0, ge=0, le=300, description="Start this fault this many seconds after the first one (a staggered, second fault).")

    @model_validator(mode="after")
    def _check(self) -> "LabFault":
        if self.type == "stop_container" and not self.container:
            raise ValueError("stop_container needs 'container'")
        if self.type == "chaos":
            if not self.service_url:
                raise ValueError("chaos needs 'service_url'")
            if not (self.error_rate or self.latency_ms):
                raise ValueError("chaos needs error_rate or latency_ms")
        if self.type == "network":
            if not self.proxy or not self.toxic:
                raise ValueError("network needs 'proxy' and 'toxic'")
            if self.toxic == "latency" and not self.latency_ms:
                raise ValueError("a latency toxic needs latency_ms")
        return self

    def label(self) -> str:
        if self.type == "stop_container":
            return f"stop container {self.container}"
        if self.type == "chaos":
            return f"chaos {self.service_url} error_rate={self.error_rate} latency_ms={self.latency_ms}"
        return f"network {self.proxy}: {self.toxic}" + (f" {self.latency_ms}ms" if self.toxic == "latency" else "")


class LabScenario(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_]*$")
    title: str
    description: str = ""
    category: Literal["service_crash", "http_error", "latency", "network", "multi_fault"]
    system_id: str = "commerce-demo"
    faults: list[LabFault] = Field(min_length=1, max_length=3)
    root_causes: list[str] = Field(min_length=1, description="Ground truth: services that are really broken.")
    requires_toxiproxy: bool = False
    source: str = "lab"  # "lab" (the lab scenario folder) or "phase5" (the phase 5 scenario folder)

    @model_validator(mode="after")
    def _check(self) -> "LabScenario":
        self.requires_toxiproxy = any(f.type == "network" for f in self.faults)
        return self


class ExperimentEvent(BaseModel):
    seq: int
    at: str
    type: str
    detail: dict[str, Any] = Field(default_factory=dict)


class StageState(BaseModel):
    stage: str
    state: Literal["pending", "running", "ok", "failed", "rejected", "skipped"]
    detail: str = ""


class ExperimentReport(BaseModel):
    outcome: Outcome
    incident_id: str | None = None
    detected: bool = False
    mttd_s: float | None = None
    rca_candidates: list[str] = Field(default_factory=list)
    root_causes: list[str] = Field(default_factory=list)
    rca_hits: list[str] = Field(default_factory=list)  # ground-truth causes the diagnosis named
    proposed_action: str | None = None
    safety_decision: str | None = None
    recovery_status: str | None = None
    verification_status: str | None = None
    system_healthy_at_end: bool | None = None
    cleanup_ok: bool | None = None
    duration_s: float | None = None
    # what the AGENTS achieved, kept apart from what the lab's own cleanup repaired afterwards
    recovery_state: str | None = None
    faults: list[dict[str, Any]] = Field(default_factory=list)
    agents_recovered: bool | None = Field(None, description="True only if no injected fault was still active when the lab started its cleanup.")
    cleanup_repaired: list[str] = Field(default_factory=list, description="Faults that were STILL ACTIVE when cleanup started: repaired by the lab, not by the agents.")
    notes: list[str] = Field(default_factory=list)


class ExperimentRecord(BaseModel):
    experiment_id: str
    scenario_id: str
    scenario_title: str
    system_id: str
    status: ExperimentStatus
    started_at: str
    finished_at: str | None = None
    fault_injected_at: str | None = None
    incident_id: str | None = None
    report: ExperimentReport | None = None


class StartRequest(BaseModel):
    scenario_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_]*$")


class ExperimentDetail(ExperimentRecord):
    stages: list[StageState] = Field(default_factory=list)
    events: list[ExperimentEvent] = Field(default_factory=list)
