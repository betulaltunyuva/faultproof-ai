"""Feature 9, phase 0: the overall recovery / verification state of an incident can no longer contradict its own verification.

Real run (Feature 8 follow-up): FULLY_RECOVERED was measured, then a re-analysis round that executed nothing wrote PARTIALLY_RECOVERED over it
and left the incident-level verification at ``not_started``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.agents.state_reconcile import apply_reconciliation, last_end_to_end, reconcile_state
from app.schemas.decision import AgentDecision
from app.schemas.incident import FaultState, IncidentRecord
from tests.test_multi_fault import MultiRig, fast, multi

pytestmark = pytest.mark.anyio

T0 = "2026-12-05T16:13:39.609+00:00"
T1 = "2026-12-05T16:14:10.000+00:00"


def decision(i: int, scope: str | None, state: str, verified: bool, at: str = T0, status: str = "ok") -> AgentDecision:
    summary = {"scope": scope} if scope else {}
    return AgentDecision(id=i, incident_id="INC-001", agent="verification", attempt=1, status=status, input_summary=summary, output={"state": state, "verified": verified}, created_at=at)  # type: ignore[arg-type]


def incident(recovery_state: str | None, verification: str, *statuses: str) -> IncidentRecord:
    faults = [FaultState(fault_id=f"F{n}", root_cause=f"svc{n}", status=s) for n, s in enumerate(statuses, 1)]  # type: ignore[arg-type]
    return IncidentRecord(incident_id="INC-001", system_id="x", affected_services=["a"], detected_at=T0, updated_at=T0, faults=faults, recovery_state=recovery_state, verification_status=verification)  # type: ignore[arg-type]


def test_the_contradiction_from_the_real_run_is_repaired_when_the_record_is_read() -> None:
    old = incident("PARTIALLY_RECOVERED", "not_started", "recovered")
    shown = apply_reconciliation(old, [decision(1, "end_to_end", "FULLY_RECOVERED", True)])
    assert shown.recovery_state == "FULLY_RECOVERED" and shown.verification_status == "passed"
    assert shown.state_reconciled and "round that made no check" in shown.state_reconciled
    assert old.recovery_state == "PARTIALLY_RECOVERED"  # reading never rewrites the stored record


def test_a_consistent_record_is_left_alone() -> None:
    ok = incident("FULLY_RECOVERED", "passed", "recovered")
    assert apply_reconciliation(ok, [decision(1, "end_to_end", "FULLY_RECOVERED", True)]) is ok
    partial = incident("PARTIALLY_RECOVERED", "failed", "recovered", "failed")
    assert apply_reconciliation(partial, [decision(1, "end_to_end", "PARTIALLY_RECOVERED", False)]) is partial


def test_nothing_is_upgraded_without_a_real_passing_end_to_end_check() -> None:
    assert not reconcile_state(incident("PARTIALLY_RECOVERED", "not_started", "recovered"), []).changed  # no verification at all
    assert not reconcile_state(incident("PARTIALLY_RECOVERED", "failed", "recovered"), [decision(1, "fault", "passed", True)]).changed  # one fault's check is not the whole system
    assert not reconcile_state(incident("PARTIALLY_RECOVERED", "failed", "recovered", "needs_attention"), [decision(1, "end_to_end", "FULLY_RECOVERED", True)]).changed  # a fault is still open


def test_the_newest_end_to_end_check_wins_a_later_failure_is_not_hidden() -> None:
    ds = [decision(1, "end_to_end", "FULLY_RECOVERED", True, T0), decision(2, "end_to_end", "PARTIALLY_RECOVERED", False, T1)]
    assert last_end_to_end(ds).id == 2  # type: ignore[union-attr]
    assert not reconcile_state(incident("PARTIALLY_RECOVERED", "failed", "recovered"), ds).changed
    assert last_end_to_end([decision(3, "end_to_end", "x", False, status="error")]) is None


def test_an_overall_failure_with_a_not_started_verification_is_shown_as_failed_verification() -> None:
    r = reconcile_state(incident("FAILED", "not_started", "failed"), [decision(1, "end_to_end", "FAILED", False)])
    assert r.recovery_state == "FAILED" and r.verification_status == "failed"


def test_incidents_without_tracked_faults_are_not_touched() -> None:
    plain = IncidentRecord(incident_id="INC-001", system_id="x", affected_services=["a"], detected_at=T0, updated_at=T0, verification_status="passed")
    assert apply_reconciliation(plain, [decision(1, None, "FULLY_RECOVERED", True)]) is plain


async def test_a_second_round_that_does_nothing_keeps_the_measured_recovery(tmp_path: Path) -> None:
    """The real sequence: recover and verify, then the incident is analysed again (a new symptom appeared) and there is nothing left to do."""
    rig = MultiRig(tmp_path, fast(multi(safety={"max_recovery_attempts": 2})))
    first = await rig.run()
    assert first.status == "recovered" and rig.stored().recovery_state == "FULLY_RECOVERED"
    again = await rig.orchestrator().analyze(rig.incident_id)
    stored = rig.stored()
    assert again.status == "recovered", again
    assert stored.recovery_state == "FULLY_RECOVERED" and stored.verification_status == "passed"
    assert rig.docker.restarted == ["fake-db", "fake-api"]  # nothing was executed a second time
    assert apply_reconciliation(stored, rig.repo.list_decisions(rig.incident_id)) is stored  # stored state and shown state agree
    rechecks = [d for d in rig.decisions("verification") if d.input_summary.get("reason")]
    assert rechecks and rechecks[-1].output["state"] == "FULLY_RECOVERED"  # the system was looked at again, not assumed
