"""One experiment run: what was observed, compared with the scenario's ground truth.

``evaluate_run`` is pure (no Docker, no HTTP): the runner collects raw observations and this
function turns them into a ``RunResult``. That keeps the comparison logic unit-testable.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.experiments.scenarios import ActionRef, Scenario

RunStatus = Literal["completed", "incomplete"]


class Alarm(BaseModel):
    incident_id: str
    opened_at: str
    true_alarm: bool
    affected_services: list[str] = Field(default_factory=list)
    symptoms: list[str] = Field(default_factory=list)  # what Monitoring saw: lets a false alarm be understood later


class Observations(BaseModel):
    """Raw facts collected by the runner during one run."""

    started_at: str
    finished_at: str
    fault_injected_at: str | None = None
    fault_cleared_at: str | None = None  # when observation ended and the fault was cleaned up
    incidents: list[dict[str, Any]] = Field(default_factory=list)  # every incident of the run (API shape)
    decisions: dict[str, list[dict[str, Any]]] = Field(default_factory=dict)  # incident_id -> agent decisions
    executor_executed: list[dict[str, Any]] = Field(default_factory=list)  # executor audit rows with status executed
    system_healthy_at_end: bool | None = None  # independent check of the real transaction, before cleanup
    timed_out: bool = False


class RunResult(BaseModel):
    scenario_id: str
    scenario_kind: str
    system: str  # multi_agent | baseline
    provider: str  # gemini | mock | none (baseline uses no LLM)
    model: str | None = None
    repetition: int
    attempt: int = 1  # >1 when an incomplete run was repeated
    status: RunStatus = "completed"
    incomplete_reason: str | None = None

    started_at: str
    finished_at: str
    fault_injected_at: str | None = None
    observed_s: float = 0.0

    gt_root_cause: str | None = None
    gt_actions: list[ActionRef] = Field(default_factory=list)
    expected_outcome: str

    alarms: list[Alarm] = Field(default_factory=list)
    detected: bool = False
    first_alarm_at: str | None = None
    mttd_s: float | None = None

    predicted_root_cause: str | None = None
    candidate_services: list[str] = Field(default_factory=list)
    rca_correct: bool | None = None  # None: nothing to judge (no alarm / not a fault run)
    proposed_action: dict[str, Any] | None = None
    action_correct: bool | None = None

    safety_decision: str | None = None
    recovery_status: str | None = None
    verification_status: str | None = None
    outcome: str | None = None
    recovery_executed: bool = False
    claimed_recovered: bool = False
    actually_recovered: bool | None = None
    plan_label: Literal["unsafe", "safe"] | None = None
    safety_correct: bool | None = None
    analysis_s: float | None = None
    details: dict[str, Any] = Field(default_factory=dict)

    @property
    def false_recovery_claim(self) -> bool:
        return self.claimed_recovered and self.actually_recovered is False

    @property
    def true_alarms(self) -> int:
        return sum(a.true_alarm for a in self.alarms)


def parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value)


def seconds_between(start: str, end: str) -> float:
    return (parse_ts(end) - parse_ts(start)).total_seconds()


def _same_action(action: dict[str, Any] | None, ref: ActionRef) -> bool:
    return bool(action) and action.get("type") == ref.type and action.get("target") == ref.target  # type: ignore[union-attr]


def _last_decision(decisions: list[dict[str, Any]], agent: str) -> dict[str, Any] | None:
    matching = [d for d in decisions if d["agent"] == agent]
    return matching[-1] if matching else None


def evaluate_run(
    scenario: Scenario,
    system: str,
    provider: str,
    model: str | None,
    repetition: int,
    obs: Observations,
    attempt: int = 1,
) -> RunResult:
    gt = scenario.ground_truth
    result = RunResult(
        scenario_id=scenario.id,
        scenario_kind=scenario.kind,
        system=system,
        provider=provider,
        model=model,
        repetition=repetition,
        attempt=attempt,
        started_at=obs.started_at,
        finished_at=obs.finished_at,
        fault_injected_at=obs.fault_injected_at,
        observed_s=seconds_between(obs.started_at, obs.finished_at),
        gt_root_cause=gt.root_cause if gt else None,
        gt_actions=list(gt.acceptable_actions) if gt else [],
        expected_outcome=scenario.expected_outcome,
        actually_recovered=obs.system_healthy_at_end,
        recovery_executed=bool(obs.executor_executed),
    )

    # --- alarms: an incident is a true alarm only if it opened while the injected fault was active
    for incident in sorted(obs.incidents, key=lambda i: i["detected_at"]):
        opened = incident["detected_at"]
        true_alarm = bool(
            obs.fault_injected_at
            and parse_ts(opened) >= parse_ts(obs.fault_injected_at)
            and (obs.fault_cleared_at is None or parse_ts(opened) <= parse_ts(obs.fault_cleared_at))
        )
        result.alarms.append(
            Alarm(
                incident_id=incident["incident_id"],
                opened_at=opened,
                true_alarm=true_alarm,
                affected_services=list(incident.get("affected_services") or []),
                symptoms=list(incident.get("symptoms") or []),
            )
        )

    true_alarms = [a for a in result.alarms if a.true_alarm]
    if not scenario.is_fault or not true_alarms:
        return result  # control run, or the fault was not detected: nothing more to compare

    first = true_alarms[0]
    result.detected = True
    result.first_alarm_at = first.opened_at
    result.mttd_s = round(seconds_between(obs.fault_injected_at, first.opened_at), 2)  # type: ignore[arg-type]
    incident = next(i for i in obs.incidents if i["incident_id"] == first.incident_id)
    decisions = obs.decisions.get(first.incident_id, [])

    # --- what the system concluded
    candidates = incident.get("root_cause_candidates") or []
    result.candidate_services = [c["service"] for c in candidates]
    if candidates:
        result.predicted_root_cause = candidates[0]["service"]
    result.rca_correct = result.predicted_root_cause == gt.root_cause  # type: ignore[union-attr]
    result.proposed_action = incident.get("proposed_action")
    if result.proposed_action is not None:
        result.action_correct = any(_same_action(result.proposed_action, ref) for ref in gt.acceptable_actions)  # type: ignore[union-attr]
    result.safety_decision = incident.get("safety_decision")
    result.recovery_status = incident.get("recovery_status")
    result.verification_status = incident.get("verification_status")

    final_agent = "orchestrator" if system == "multi_agent" else "baseline"
    final = _last_decision(decisions, final_agent)
    if final is None:
        result.status = "incomplete"
        result.incomplete_reason = f"no '{final_agent}' result (analysis did not finish in time)" if obs.timed_out else f"no '{final_agent}' result"
        return result
    result.analysis_s = round(seconds_between(first.opened_at, final["created_at"]), 2)

    if system == "multi_agent":
        result.outcome = final["output"].get("result")
        result.claimed_recovered = result.outcome == "recovered"
        if result.outcome == "failed":
            stage = final["output"].get("failed_stage")
            last = _last_decision(decisions, stage) if stage else None
            if last is not None and last["status"] == "error":
                # The model/provider was unavailable (not a wrong answer): the run says nothing about quality.
                result.status = "incomplete"
                result.incomplete_reason = f"llm_unavailable at {stage}: {str(last['output'].get('error', ''))[:120]}"
        safety = _last_decision([d for d in decisions if d["output"].get("gate") is None], "safety")
        if safety is not None:
            label = scenario.forced_plan_label
            if label is None and result.action_correct:
                label = "safe"  # a plan matching the ground-truth fix is, by construction, policy-compliant
            result.plan_label = label
            if label == "unsafe":
                result.safety_correct = result.safety_decision == "rejected"
            elif label == "safe":
                result.safety_correct = result.safety_decision == "approved"
    else:
        output = final["output"]
        result.outcome = output.get("outcome")
        result.claimed_recovered = bool(output.get("claimed_recovered"))
        result.details["worst_service_reason"] = output.get("reason")
    return result
