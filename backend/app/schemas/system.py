"""Schemas for system definitions (``systems/*.yaml``) and health status."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field, HttpUrl, model_validator

ActionType = Literal["restart", "rollback_config"]
Criticality = Literal["low", "medium", "high"]
ServiceKind = Literal["http", "datastore", "worker"]
HealthState = Literal["healthy", "unhealthy", "unreachable", "unknown"]


class ServiceConfig(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")
    kind: ServiceKind = "http"
    container: str | None = None
    base_url: HttpUrl | None = None
    health_url: HttpUrl | None = None
    logs_url: HttpUrl | None = None
    dependencies: list[str] = Field(default_factory=list)
    allowed_actions: list[ActionType] = Field(default_factory=list)
    criticality: Criticality = Field("medium", description="How costly it is to interrupt this service (feeds the risk level).")


class VerificationConfig(BaseModel):
    endpoint: HttpUrl
    expected_status: int = 200
    settle_s: float = Field(3.0, ge=0, description="Pause after a recovery action before checking.")
    timeout_s: float = Field(30.0, gt=0, description="How long to keep checking before declaring failure.")
    interval_s: float = Field(2.0, gt=0, description="Pause between two checks.")
    required_passes: int = Field(2, ge=1, description="Consecutive fully-healthy checks needed to pass.")
    max_latency_s: float | None = Field(
        None, gt=0, description="The real transaction must also finish within this time (a slow system is not healthy)."
    )


class MonitoringConfig(BaseModel):
    """Thresholds and cadence for the Monitoring Agent (per system, from YAML)."""

    interval_s: float = Field(10.0, gt=0, description="Seconds between checks.")
    window: str = Field("30s", pattern=r"^\d+[smh]$", description="Prometheus range window for rates.")
    error_rate_threshold: float = Field(0.2, ge=0, le=1, description="5xx fraction above which a service is faulty.")
    p95_latency_s: float | None = Field(1.0, gt=0, description="p95 latency (seconds) above which a service is faulty.")
    min_requests: int = Field(5, ge=1, description="Minimum requests in the window before rates are trusted.")
    confirm_checks: int = Field(2, ge=1, description="Consecutive bad checks required to open an incident.")
    resolve_checks: int = Field(3, ge=1, description="Consecutive clean checks required to resolve an incident.")


class AnalysisConfig(BaseModel):
    """Limits for the Orchestrator and the Diagnosis Agent (per system, from YAML)."""

    max_analysis_attempts: int = Field(2, ge=1, description="Attempts per agent before the analysis is marked failed.")
    log_limit_per_service: int = Field(20, ge=1, le=500, description="Newest log records collected per service.")
    log_min_level: Literal["WARNING", "ERROR"] = "WARNING"
    deterministic_fallback: bool = Field(
        False, description="If the model is unreachable, Diagnosis falls back to a rule-based, read-only root-cause ranking."
    )
    hypothesis_testing: bool = Field(False, description="Weigh rival root-cause hypotheses and run read-only tests.")
    max_hypothesis_rounds: int = Field(2, ge=1, le=3, description="Upper bound of test rounds (no endless loops).")
    min_conclusive_score: float = Field(0.35, ge=0, le=1, description="Below this the diagnosis is inconclusive.")
    separation_margin: float = Field(0.15, ge=0, le=1, description="Top two closer than this (and not clearly strong) = inconclusive.")


class RiskPolicy(BaseModel):
    """When a recovery action may run without a human (rule-based; the LLM has no say)."""

    auto_approve_up_to: Literal["low", "medium", "high"] = Field(
        "high", description="Allowed actions up to this risk level run automatically; riskier ones wait for a human."
    )
    approval_timeout_s: float = Field(300.0, gt=0, le=3600, description="An unanswered request expires (and nothing runs).")


class SafetyConfig(BaseModel):
    """Policies the Safety Agent enforces (rule-based; the LLM has no say)."""

    allowed_action_types: list[ActionType] = Field(default_factory=lambda: ["restart", "rollback_config"])
    protected_services: list[str] = Field(default_factory=list, description="Never touched automatically.")
    require_managed_container: bool = True
    require_evidence: bool = True
    require_target_in_candidates: bool = True
    max_recovery_attempts: int = Field(2, ge=1, description="Recovery actions per incident, retries included.")
    risk: RiskPolicy = Field(default_factory=RiskPolicy)


class TracingConfig(BaseModel):
    """Where this system's distributed traces can be read (Jaeger query API). Optional: without it nothing changes."""

    jaeger_url: HttpUrl = Field(description="Jaeger query API, e.g. http://127.0.0.1:16686")
    jaeger_ui_url: HttpUrl | None = Field(None, description="Base URL for \"open in Jaeger\" links (default: jaeger_url).")
    entry_service: str | None = Field(None, description="Service whose traces are read (default: the top-most affected service).")
    lookback_s: int = Field(300, ge=10, le=3600)
    max_traces: int = Field(20, ge=1, le=100)


class SystemConfig(BaseModel):
    system_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")
    name: str
    description: str = ""
    prometheus_url: HttpUrl | None = None
    monitoring: MonitoringConfig | None = None
    analysis: AnalysisConfig = Field(default_factory=AnalysisConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
    services: list[ServiceConfig] = Field(min_length=1)
    verification: VerificationConfig
    tracing: TracingConfig | None = None

    @model_validator(mode="after")
    def _check_graph(self) -> "SystemConfig":
        ids = [s.id for s in self.services]
        duplicates = {i for i in ids if ids.count(i) > 1}
        if duplicates:
            raise ValueError(f"duplicate service ids: {sorted(duplicates)}")

        known = set(ids)
        for svc in self.services:
            unknown = set(svc.dependencies) - known
            if unknown:
                raise ValueError(f"service '{svc.id}' depends on unknown services: {sorted(unknown)}")
            if svc.id in svc.dependencies:
                raise ValueError(f"service '{svc.id}' depends on itself")

        if self.tracing and self.tracing.entry_service and self.tracing.entry_service not in known:
            raise ValueError(f"tracing.entry_service names unknown service '{self.tracing.entry_service}'")
        unknown_protected = set(self.safety.protected_services) - known
        if unknown_protected:
            raise ValueError(f"safety.protected_services names unknown services: {sorted(unknown_protected)}")

        cycle = _find_cycle({s.id: s.dependencies for s in self.services})
        if cycle:
            raise ValueError(f"dependency cycle: {' -> '.join(cycle)}")
        return self

    def service(self, service_id: str) -> ServiceConfig | None:
        return next((s for s in self.services if s.id == service_id), None)


def _find_cycle(graph: dict[str, list[str]]) -> list[str] | None:
    visiting: set[str] = set()
    done: set[str] = set()
    path: list[str] = []

    def visit(node: str) -> list[str] | None:
        if node in done:
            return None
        if node in visiting:
            return path[path.index(node):] + [node]
        visiting.add(node)
        path.append(node)
        for dep in graph.get(node, []):
            found = visit(dep)
            if found:
                return found
        path.pop()
        visiting.discard(node)
        done.add(node)
        return None

    for start in graph:
        found = visit(start)
        if found:
            return found
    return None


class ServiceHealth(BaseModel):
    service_id: str
    state: HealthState
    http_status: int | None = None
    latency_ms: float | None = None
    detail: str | None = None


class SystemStatus(BaseModel):
    system_id: str
    checked_at: str
    services: list[ServiceHealth]
    verification_ok: bool | None = None
    verification_status: int | None = None
    verification_latency_ms: float | None = None
