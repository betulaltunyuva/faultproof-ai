"""Safety Agent: decides whether a proposed action may be carried out. Rule-based, no LLM.

The policies come from the system definition (``safety:`` section and each service's
``allowed_actions``). Every rule is evaluated and recorded; the action is approved only if all pass.
Anything it cannot verify (for example an unreachable executor) counts as a failed rule: it fails closed.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import httpx

from app.agents.risk import RiskAssessment, assess_risk
from app.schemas.incident import IncidentRecord
from app.schemas.system import SystemConfig
from app.tools.executor_client import ExecutorClient, ExecutorUnavailable
from app.tools.prometheus import PrometheusClient
from app.tools.release import read_release, version_health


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

    def __init__(self, system: SystemConfig, executor: ExecutorClient, http: httpx.AsyncClient | None = None) -> None:
        self.system = system
        self._executor = executor
        self._http = http  # read-only: the release endpoint and Prometheus (needed to judge a rollback_deployment)

    async def _release_checks(self, service_id: str, add) -> None:  # type: ignore[no-untyped-def]
        """rollback_deployment only goes back to a release that is KNOWN to have been healthy. Anything it cannot establish fails closed."""
        service = self.system.service(service_id)
        if service is None or service.release_url is None:
            add("release_known", False, f"'{service_id}' has no release endpoint (release_url) in the system definition: nothing to roll back to")
            return
        if self._http is None:
            add("release_known", False, "cannot read the release history (no HTTP client); failing closed")
            return
        info = await read_release(self._http, service)
        if info is None:
            add("release_known", False, f"the release endpoint of '{service_id}' could not be read; failing closed")
            return
        add("release_known", True, f"'{service_id}' runs release {info.current}")
        if not info.previous:
            add("previous_release_exists", False, f"'{service_id}' has no previous release to go back to")
            return
        add("previous_release_exists", True, f"previous release is {info.previous}")
        if self.system.prometheus_url is None:
            add("previous_release_healthy", False, "no Prometheus configured: a healthy period of the previous release cannot be verified; failing closed")
            return
        health = await version_health(PrometheusClient.for_system(self._http, self.system), self.system, info, info.previous)
        add("previous_release_healthy", health.state == "healthy", health.detail or f"previous release {info.previous}: {health.state}")
    async def review(self, incident: IncidentRecord, recovery_attempts_used: int, max_attempts: int | None = None) -> SafetyVerdict:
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

        if action.type == "rollback_deployment" and service is not None:
            await self._release_checks(service.id, add)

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

        if incident.diagnosis_inconclusive and not self.system.analysis.hypothesis_testing:
            add("evidence_sufficient", False, "the evidence did not hold together (contradictions or only untrusted text behind the diagnosis); no automatic action")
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

        limit = max_attempts if max_attempts is not None else policy.max_recovery_attempts
        add(
            "recovery_attempt_limit",
            recovery_attempts_used < limit,
            f"{recovery_attempts_used} of {limit} recovery attempts used",
        )
        return SafetyVerdict(all(c.passed for c in checks), checks, risk)

    def review_plan(self, steps: list[dict[str, object]], busy_targets: set[str] | frozenset[str] = frozenset()) -> tuple[SafetyVerdict, SafetyVerdict]:
        """Two SEPARATE verdicts on a whole candidate plan, before anything is simulated.

        1. ``simulation``: may this plan be tried in the sandbox? (every action type and target is a known, permitted one, has a sandbox copy,
           and the steps do not overlap on one service)
        2. ``real``: could this plan, if it won, be applied to the real system? (static policies only: the full review with risk, approval
           and attempt limits still happens again, step by step, right before the real action; a successful simulation never replaces it)
        """
        policy = self.system.safety
        sim = self.system.simulation
        by_container = {s.container: s for s in self.system.services if s.container}
        sim_checks: list[Check] = []
        real_checks: list[Check] = []
        targets: dict[str, set[str]] = {}
        for step in steps:
            action = step["action"]  # type: ignore[index]
            kind, target = action["type"], action.get("target")  # type: ignore[index, union-attr]
            where = f"{step.get('step_id')}: {kind} {target}"
            service = by_container.get(target or "")
            known = service is not None and kind in ("restart", "rollback_config", "rollback_deployment")
            sim_checks.append(Check("known_action_and_target", known, f"{where} " + ("is a known action on a known service" if known else "is not a known action on a service of this system")))
            if service is None:
                continue
            targets.setdefault(service.id, set()).add(f"{step.get('step_id')}:{kind}")
            has_copy = sim is not None and sim.enabled and service.id in sim.services
            sim_checks.append(Check("sandbox_copy_exists", has_copy, f"service '{service.id}' " + ("has" if has_copy else "has no") + " sandbox copy"))
            ok_type = kind in policy.allowed_action_types
            real_checks.append(Check("action_type_permitted", ok_type, f"{where}: '{kind}' " + ("is" if ok_type else "is not") + f" in safety.allowed_action_types {policy.allowed_action_types}"))
            ok_service = kind in service.allowed_actions
            real_checks.append(Check("action_allowed_for_service", ok_service, f"{where}: '{kind}' " + ("is" if ok_service else "is not") + f" in allowed_actions of '{service.id}'"))
            protected = service.id in policy.protected_services
            real_checks.append(Check("service_not_protected", not protected, f"service '{service.id}' " + ("is protected" if protected else "is not protected")))
            busy = (target or "") in busy_targets
            real_checks.append(Check("target_not_busy", not busy, f"'{target}' " + ("is being worked on by another recovery right now" if busy else "is free")))
        overlapping = {sid: sorted(a) for sid, a in targets.items() if len(a) > 1}
        for check_list in (sim_checks, real_checks):
            check_list.append(Check("no_overlapping_steps", not overlapping, "no two steps act on the same service" if not overlapping else f"several steps act on the same service: {overlapping}"))
        if not steps:
            sim_checks.append(Check("plan_has_steps", False, "the plan has no step"))
        return SafetyVerdict(all(c.passed for c in sim_checks), sim_checks), SafetyVerdict(all(c.passed for c in real_checks), real_checks)

    def may_retry(self, recovery_attempts_used: int, max_attempts: int | None = None) -> SafetyVerdict:
        """The "is a new attempt safe?" gate after a failed verification."""
        limit = max_attempts if max_attempts is not None else self.system.safety.max_recovery_attempts
        ok = recovery_attempts_used < limit
        return SafetyVerdict(
            ok,
            [Check("recovery_attempt_limit", ok, f"{recovery_attempts_used} of {limit} recovery attempts used")],
        )
