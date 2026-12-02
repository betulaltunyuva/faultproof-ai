"""Safety Agent: decides whether a proposed action may be carried out. Rule-based, no LLM.

The policies come from the system definition (``safety:`` section and each service's
``allowed_actions``). Every rule is evaluated and recorded; the action is approved only if all pass.
Anything it cannot verify (for example an unreachable executor) counts as a failed rule: it fails closed.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.agents.risk import RiskAssessment, assess_risk
from app.schemas.incident import IncidentRecord
from app.schemas.system import SystemConfig
from app.tools.executor_client import ExecutorClient, ExecutorUnavailable


@dataclass
class Check:
    rule: str
    passed: bool
    detail: str

    def as_dict(self) -> dict[str, object]:
        return {"rule": self.rule, "passed": self.passed, "detail": self.detail}


@dataclass
class SafetyVerdict:
    approved: bool
    checks: list[Check] = field(default_factory=list)
    risk: RiskAssessment | None = None

    @property
    def reasons(self) -> list[str]:
        return [f"{c.rule}: {c.detail}" for c in self.checks if not c.passed]

    def as_output(self) -> dict[str, object]:
        out: dict[str, object] = {
            "decision": "approved" if self.approved else "rejected",
            "reasons": self.reasons,
            "checks": [c.as_dict() for c in self.checks],
        }
        if self.risk is not None:
            out["risk"] = self.risk.model_dump()
        return out


class SafetyAgent:
    name = "safety"

    def __init__(self, system: SystemConfig, executor: ExecutorClient) -> None:
        self.system = system
        self._executor = executor

    async def review(self, incident: IncidentRecord, recovery_attempts_used: int) -> SafetyVerdict:
        """Check the incident's proposed action against every policy."""
        policy = self.system.safety
        checks: list[Check] = []

        def add(rule: str, passed: bool, detail: str) -> None:
            checks.append(Check(rule, passed, detail))

        action = incident.proposed_action
        if action is None:
            add("action_proposed", False, "Planning did not propose an action")
            return SafetyVerdict(False, checks)
        add("action_proposed", True, f"{action.type} -> {action.target}")

        if action.type == "no_action":
            add("automatic_action_requested", False, "Planning chose to avoid automatic intervention; nothing to execute")
            return SafetyVerdict(False, checks)

        add(
            "action_type_permitted",
            action.type in policy.allowed_action_types,
            f"'{action.type}' " + ("is" if action.type in policy.allowed_action_types else "is not")
            + f" in safety.allowed_action_types {policy.allowed_action_types}",
        )

        service = next((s for s in self.system.services if s.container == action.target), None)
        add(
            "target_is_known_service",
            service is not None,
            f"'{action.target}' is the container of service '{service.id}'" if service
            else f"'{action.target}' is not the container of any service in the system definition",
        )
        if service is not None:
            add(
                "service_not_protected",
                service.id not in policy.protected_services,
                f"service '{service.id}' " + ("is protected" if service.id in policy.protected_services else "is not protected"),
            )
            add(
                "action_allowed_for_service",
                action.type in service.allowed_actions,
                f"'{action.type}' " + ("is" if action.type in service.allowed_actions else "is not")
                + f" in allowed_actions of '{service.id}' {service.allowed_actions}",
            )

        if policy.require_managed_container and action.target:
            try:
                info = await self._executor.container_info(action.target)
                add(
                    "container_managed",
                    info.exists and info.managed,
                    f"container '{action.target}' " + (
                        "does not exist" if not info.exists
                        else "carries faultproof.managed=true" if info.managed
                        else "is not managed (faultproof.managed label missing)"
                    ),
                )
            except ExecutorUnavailable as exc:
                add("container_managed", False, f"cannot verify, executor unavailable ({exc}); failing closed")

        if policy.require_evidence:
            with_evidence = [c for c in incident.root_cause_candidates if c.evidence_ids]
            add(
                "evidence_present",
                bool(with_evidence),
                f"{len(with_evidence)} root-cause candidate(s) with evidence",
            )
        if policy.require_target_in_candidates and service is not None:
            diagnosed = {c.service for c in incident.root_cause_candidates}
            add(
                "target_in_root_cause_candidates",
                service.id in diagnosed,
                f"service '{service.id}' " + ("is" if service.id in diagnosed else "is not") + f" a diagnosed candidate {sorted(diagnosed)}",
            )

        if self.system.analysis.hypothesis_testing:
            add(
                "diagnosis_conclusive",
                not incident.diagnosis_inconclusive,
                "the hypothesis tests separated the root-cause candidates"
                if not incident.diagnosis_inconclusive
                else "the diagnosis is inconclusive (evidence does not separate the hypotheses); no automatic action",
            )

        risk = assess_risk(self.system, incident, recovery_attempts_used)
        if risk is not None:
            add(
                "risk_acceptable",
                risk.level != "unacceptable",
                f"risk level {risk.level} ({risk.points} points); "
                + ("never allowed" if risk.level == "unacceptable" else f"decision: {risk.decision}"),
            )

        add(
            "recovery_attempt_limit",
            recovery_attempts_used < policy.max_recovery_attempts,
            f"{recovery_attempts_used} of {policy.max_recovery_attempts} recovery attempts used",
        )
        return SafetyVerdict(all(c.passed for c in checks), checks, risk)

    def may_retry(self, recovery_attempts_used: int) -> SafetyVerdict:
        """The "is a new attempt safe?" gate after a failed verification."""
        limit = self.system.safety.max_recovery_attempts
        ok = recovery_attempts_used < limit
        return SafetyVerdict(
            ok,
            [Check("recovery_attempt_limit", ok, f"{recovery_attempts_used} of {limit} recovery attempts used")],
        )
