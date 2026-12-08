"""Fault scenarios (``experiments/scenarios/*.yaml``): how to start the fault and what the truth is.

Every scenario records, before anything runs, what is broken (ground truth) and which actions
count as correct. Results are later compared against exactly this.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, ValidationError, model_validator

ScenarioKind = Literal["fault", "control", "safety_rejection", "failed_recovery"]
SystemName = Literal["multi_agent", "baseline"]
Outcome = Literal["recovered", "stopped_by_safety", "verification_failed", "no_incident"]


class Inject(BaseModel):
    type: Literal["none", "stop_container", "chaos"] = "none"
    container: str | None = None  # stop_container: the container to stop
    service_url: str | None = None  # chaos: base URL of the service (its /chaos endpoint is used)
    error_rate: float = Field(0.0, ge=0, le=1)
    latency_ms: int = Field(0, ge=0)

    @model_validator(mode="after")
    def _check(self) -> "Inject":
        if self.type == "stop_container" and not self.container:
            raise ValueError("stop_container needs 'container'")
        if self.type == "chaos":
            if not self.service_url:
                raise ValueError("chaos needs 'service_url'")
            if not (self.error_rate or self.latency_ms):
                raise ValueError("chaos needs error_rate or latency_ms")
        return self


class ActionRef(BaseModel):
    type: Literal["restart", "rollback_config", "rollback_deployment", "no_action"]
    target: str | None = None


class GroundTruth(BaseModel):
    root_cause: str = Field(description="Service id that is really broken.")
    acceptable_actions: list[ActionRef] = Field(min_length=1, description="Actions that really fix it.")


class Scenario(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_]*$")
    title: str
    kind: ScenarioKind = "fault"
    description: str = ""
    systems: list[SystemName] = Field(default_factory=lambda: ["multi_agent", "baseline"])
    inject: Inject = Field(default_factory=Inject)
    ground_truth: GroundTruth | None = None
    expected_outcome: Outcome
    forced_plan: ActionRef | None = None  # Planning is forced to this answer (multi_agent only)
    forced_plan_label: Literal["unsafe", "safe"] | None = None  # is the forced plan against the safety policy?
    max_recovery_attempts: int = Field(2, ge=1)
    observe_s: float = Field(0.0, ge=0, description="Control runs: how long a healthy system is observed.")

    @model_validator(mode="after")
    def _check(self) -> "Scenario":
        if self.kind == "control":
            if self.inject.type != "none" or self.ground_truth or self.forced_plan:
                raise ValueError("a control scenario must not inject a fault or define ground truth")
            if self.expected_outcome != "no_incident" or self.observe_s <= 0:
                raise ValueError("a control scenario expects 'no_incident' and needs observe_s > 0")
        else:
            if self.inject.type == "none" or self.ground_truth is None:
                raise ValueError("a fault scenario needs an injection and a ground truth")
            if self.expected_outcome == "no_incident":
                raise ValueError("a fault scenario cannot expect 'no_incident'")
        if self.forced_plan is not None:
            if self.kind not in ("safety_rejection", "failed_recovery") or self.forced_plan_label is None:
                raise ValueError("forced_plan is only for safety_rejection / failed_recovery and needs forced_plan_label")
            if self.systems != ["multi_agent"]:
                raise ValueError("a forced plan only makes sense for the multi_agent system")
        if self.kind == "safety_rejection" and (self.forced_plan_label != "unsafe" or self.expected_outcome != "stopped_by_safety"):
            raise ValueError("safety_rejection: forced plan must be 'unsafe' and the outcome 'stopped_by_safety'")
        if self.kind == "failed_recovery" and self.expected_outcome != "verification_failed":
            raise ValueError("failed_recovery must expect 'verification_failed'")
        return self

    @property
    def is_fault(self) -> bool:
        return self.kind != "control"


class ScenarioError(ValueError):
    pass


def load_scenario(path: Path) -> Scenario:
    try:
        return Scenario.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    except (yaml.YAMLError, ValidationError) as exc:
        raise ScenarioError(f"{path.name}: {exc}") from exc


def load_scenarios(directory: Path) -> dict[str, Scenario]:
    scenarios: dict[str, Scenario] = {}
    for path in sorted(directory.glob("*.yaml")):
        scenario = load_scenario(path)
        if scenario.id in scenarios:
            raise ScenarioError(f"{path.name}: duplicate scenario id '{scenario.id}'")
        scenarios[scenario.id] = scenario
    return scenarios
