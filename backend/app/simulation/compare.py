"""Compare simulated plans and decide. Deterministic, explainable, and never more optimistic than the measurements.

Order of the criteria (each only breaks ties of the one before): outcome of the simulation, risk of the real intervention, measured side effects,
number of services the plan interrupts, time to recovery, p95 latency afterwards, error rate afterwards. A value that was not measured sorts last
and is never replaced by an estimate.
"""

from __future__ import annotations

from app.schemas.system import SimulationConfig
from app.simulation.models import CONCLUSIVE, Decision, PlanSimulation, RankedPlan

OUTCOME_RANK = {"RECOVERED": 0, "PARTIALLY_RECOVERED": 1, "FAILED": 2, "INCONCLUSIVE": 3, "UNSUPPORTED": 4, "ERROR": 5, "TIMEOUT": 5, "CANCELLED": 6, "REJECTED": 7}
BIG = 10**9


def _num(value: float | None) -> float:
    return BIG if value is None else value


def sort_key(p: PlanSimulation) -> tuple[float, ...]:
    return (
        OUTCOME_RANK.get(p.status, 9),
        _num(p.risk_points),
        len(p.side_effects),
        len(p.affected_services),
        _num(p.recovery_time_s),
        _num(p.after.p95_s if p.after else None),
        _num(p.after.error_rate if p.after else None),
    )


def _describe(p: PlanSimulation) -> str:
    bits = [p.status.lower().replace("_", " ")]
    if p.risk_level:
        bits.append(f"risk {p.risk_level}")
    bits.append(f"{len(p.affected_services)} service(s) interrupted")
    if p.side_effects:
        bits.append(f"{len(p.side_effects)} side effect(s)")
    if p.recovery_time_s is not None:
        bits.append(f"recovered after {p.recovery_time_s:.0f} s")
    if p.after and p.after.p95_s is not None:
        bits.append(f"p95 {p.after.p95_s:.2f} s")
    if p.after and p.after.error_rate is not None:
        bits.append(f"errors {p.after.error_rate:.0%}")
    return ", ".join(bits)


def rank_plans(plans: list[PlanSimulation]) -> list[RankedPlan]:
    ordered = sorted(plans, key=lambda p: (sort_key(p), p.plan_id))
    ranking: list[RankedPlan] = []
    for number, p in enumerate(ordered, start=1):
        reason = _describe(p)
        if number > 1 and ordered[0].status == p.status and p.status == "RECOVERED":
            first = ordered[0]
            if (p.risk_points or 0) > (first.risk_points or 0):
                reason += f"; riskier than {first.plan_id}"
            elif len(p.side_effects) > len(first.side_effects):
                reason += f"; more side effects than {first.plan_id}"
            elif len(p.affected_services) > len(first.affected_services):
                reason += f"; interrupts more services than {first.plan_id}"
            else:
                reason += f"; not faster / not better than {first.plan_id}"
        if p.summary and p.status not in ("RECOVERED",):
            reason += f" ({p.summary})"
        ranking.append(RankedPlan(plan_id=p.plan_id, rank=number, sufficient=p.status == "RECOVERED", reason=reason))
    return ranking


def decide(plans: list[PlanSimulation], config: SimulationConfig) -> tuple[Decision, str | None, str]:
    """(decision, selected plan id, rationale). Automatic intervention continues only with a plan whose simulation fully recovered the sandbox."""
    if not plans:
        return ("proceed_unsimulated" if config.on_unsupported == "proceed" else "stop_automatic"), None, "no plan could be built for simulation"
    ranking = rank_plans(plans)
    by_id = {p.plan_id: p for p in plans}
    best = by_id[ranking[0].plan_id]
    if best.status == "RECOVERED":
        losers = [f"{r.plan_id}: {r.reason}" for r in ranking[1:]]
        why = f"{best.plan_id} ({best.label}) recovered the sandbox: {_describe(best)}."
        if losers:
            why += " Compared with " + "; ".join(losers) + "."
        return "apply_selected", best.plan_id, why
    statuses = {p.status for p in plans}
    if "CANCELLED" in statuses:
        return "stop_automatic", None, "the simulation was cancelled: no automatic action"
    if statuses <= {"REJECTED"}:
        return "stop_automatic", None, "the Safety Agent rejected every plan: no automatic action"
    if statuses & CONCLUSIVE:
        return "stop_automatic", None, (
            "no simulated plan recovered the sandbox completely (" + "; ".join(f"{r.plan_id}: {r.reason}" for r in ranking) + "): no automatic action; a person should decide"
        )
    # nothing conclusive: the simulation could not tell (fault not reproducible, Docker missing, errors, timeouts...)
    if config.on_unsupported == "proceed":
        return "proceed_unsimulated", None, (
            "the plans could not be simulated (" + "; ".join(f"{p.plan_id}: {p.status.lower()} - {p.summary}" for p in plans) + "); "
            "the original plan goes on to the normal Safety review WITHOUT simulation evidence"
        )
    return "stop_automatic", None, "the plans could not be simulated and this system requires a simulation: no automatic action"
