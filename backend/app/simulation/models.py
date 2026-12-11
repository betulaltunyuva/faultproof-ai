"""Data of the Counterfactual Recovery Simulator. Everything here is a measured or a stated fact; nothing is an estimate.

A value that could not be measured is ``None`` (and listed in ``not_measured``), never a guess.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from app.schemas.incident import ProposedAction

# How one simulated plan ended.
#   RECOVERED            every reproduced fault repaired AND the sandbox transaction verified (status, latency, error rate)
#   PARTIALLY_RECOVERED  something was repaired, something was not
#   FAILED               the plan was carried out and repaired nothing
#   INCONCLUSIVE         the simulation ran, but its result cannot be trusted (the fault was not reproduced, nothing measurable...)
#   UNSUPPORTED          this plan or fault cannot be simulated here (service without sandbox copy, no reproduction path...)
#   REJECTED             the Safety Agent refused the plan for simulation; it was not run at all
#   ERROR / TIMEOUT / CANCELLED   the simulation itself broke, ran out of time or was stopped (resources were still cleaned up)
PlanStatus = Literal["PENDING", "RUNNING", "RECOVERED", "PARTIALLY_RECOVERED", "FAILED", "INCONCLUSIVE", "UNSUPPORTED", "REJECTED", "ERROR", "TIMEOUT", "CANCELLED"]
CONCLUSIVE: set[str] = {"RECOVERED", "PARTIALLY_RECOVERED", "FAILED"}
Decision = Literal[
    "apply_selected",       # a simulated plan recovered everything: it goes on to the real Safety review
    "stop_automatic",       # simulated, and none was good enough: no automatic action
    "proceed_unsimulated",  # nothing could be simulated and the system allows the unchanged pipeline (reported as such)
    "not_simulated",        # simulation switched off / not configured
]


class Metrics(BaseModel):
    """One measurement of the sandbox: real test transactions, client side."""

    requests: int = 0
    error_rate: float | None = None
    p95_s: float | None = None
    success: bool | None = None
    unhealthy_services: list[str] = Field(default_factory=list)
    taken_at: str = ""
    note: str | None = None


class StepResult(BaseModel):
    step_id: str
    action: ProposedAction
    fault_ids: list[str] = Field(default_factory=list)
    status: Literal["executed", "failed", "skipped"] = "executed"
    detail: str = ""
    unhealthy_after: list[str] = Field(default_factory=list)
    disturbed: list[str] = Field(default_factory=list, description="Services that were healthy before this step and were not right after it (side effect).")


class FaultCheck(BaseModel):
    fault_id: str
    root_cause: str
    reproduced: bool
    repaired: bool | None = None
    detail: str = ""


class CandidatePlan(BaseModel):
    plan_id: str
    label: str
    source: str = Field(description="Where it comes from: the planner's first choice, one of its alternatives...")
    steps: list[dict[str, Any]] = Field(description="PlanStep dumps (step_id, fault_ids, action, rationale, depends_on...)")


class SafetyReview(BaseModel):
    approved: bool
    reasons: list[str] = Field(default_factory=list)
    checks: list[dict[str, Any]] = Field(default_factory=list)


class PlanSimulation(BaseModel):
    plan_id: str
    label: str
    source: str = ""
    steps: list[dict[str, Any]] = Field(default_factory=list)
    status: PlanStatus = "INCONCLUSIVE"
    summary: str = ""
    safety: SafetyReview | None = None
    baseline: Metrics | None = Field(None, description="Only for a degradation (the real transaction works, a fault state was read): the sandbox's "
                                     "own healthy measurement, the yardstick for 'reproduced' and 'repaired'.")
    before: Metrics | None = None
    after: Metrics | None = None
    step_results: list[StepResult] = Field(default_factory=list)
    fault_checks: list[FaultCheck] = Field(default_factory=list)
    verification: dict[str, Any] | None = Field(None, description="The Verification Agent's verdict on the sandbox (real test transactions).")
    recovery_time_s: float | None = None
    risk_level: str | None = None
    risk_points: int | None = None
    affected_services: list[str] = Field(default_factory=list, description="Services this plan's actions interrupt (from the dependency graph).")
    side_effects: list[str] = Field(default_factory=list)
    not_measured: list[str] = Field(default_factory=list)
    sandbox_project: str | None = None
    cleaned_up: bool | None = None
    started_at: str | None = None
    finished_at: str | None = None
    duration_s: float | None = None
    phases: dict[str, float] = Field(default_factory=dict, description="Seconds per phase of this plan's simulation (start, healthy, reproduce, "
                                     "measure_baseline for a degradation, measure_before, apply, verify, measure_after, fault_checks, cleanup), in order: where the time goes.")


class RankedPlan(BaseModel):
    plan_id: str
    rank: int
    sufficient: bool
    reason: str


class Reproduction(BaseModel):
    supported: bool
    entries: list[dict[str, Any]] = Field(default_factory=list, description="What was read from the real system (read only) and re-created in the sandbox")
    unreproducible: list[str] = Field(default_factory=list)
    note: str = ""


class SimulationReport(BaseModel):
    simulation_id: str
    incident_id: str
    system_id: str
    round: int = 1
    multi: bool = False
    status: Literal["running", "completed", "cancelled", "error"] = "running"
    decision: Decision | None = None
    rationale: str = ""
    reproduction: Reproduction | None = None
    plans: list[PlanSimulation] = Field(default_factory=list)
    ranking: list[RankedPlan] = Field(default_factory=list)
    selected_plan_id: str | None = None
    original_plan_id: str | None = None
    created_at: str = ""
    finished_at: str | None = None
    notes: list[str] = Field(default_factory=list)
