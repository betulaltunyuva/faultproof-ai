"""Alternative recovery plans to simulate. Deterministic: built only from what the Planning Agent already proposed. No LLM, no invention."""

from __future__ import annotations

from typing import Any

from app.schemas.analysis import PlanStep
from app.schemas.incident import ProposedAction
from app.simulation.models import CandidatePlan


def _label(steps: list[dict[str, Any]]) -> str:
    return " -> ".join(f"{s['action']['type']} {s['action']['target']}" for s in steps) or "no action"


def _signature(steps: list[dict[str, Any]]) -> tuple[tuple[str, str | None], ...]:
    return tuple((s["action"]["type"], s["action"]["target"]) for s in steps)


def single_fault_candidates(options: list[dict[str, Any]], fault_id: str, limit: int) -> list[CandidatePlan]:
    """One plan per distinct acting option of the planner (its first choice first). ``no_action`` is not a recovery and is never simulated."""
    plans: list[CandidatePlan] = []
    seen: set[tuple[str, str | None]] = set()
    for option in options:
        if option.get("type") == "no_action":
            continue
        key = (option["type"], option.get("target"))
        if key in seen:
            continue
        seen.add(key)
        step = PlanStep(
            step_id="S1", fault_ids=[fault_id], action=ProposedAction(type=option["type"], target=option.get("target")),
            rationale=str(option.get("rationale", "")),
        )
        steps = [step.model_dump()]
        plans.append(CandidatePlan(
            plan_id=f"P{len(plans) + 1}", label=_label(steps),
            source="the planner's first choice" if not plans else "an alternative the planner listed", steps=steps,
        ))
        if len(plans) >= limit:
            break
    return plans


def multi_fault_candidates(steps: list[PlanStep], limit: int) -> list[CandidatePlan]:
    """P1 is the plan as built (dependency order, one step per action). Further plans swap every step for its next alternative
    (same order, same faults): a plan that ends up identical to an earlier one is dropped."""
    base = [s.model_dump() for s in steps]
    if not base:
        return []
    plans = [CandidatePlan(plan_id="P1", label=_label(base), source="the planned steps as built (dependency order)", steps=base)]
    seen = {_signature(base)}
    for k in range(limit * 2):
        if len(plans) >= limit:
            break
        swapped: list[dict[str, Any]] = []
        changed = False
        for step in steps:
            acting = [a for a in step.alternatives if a.get("type") not in (None, "no_action") and (a.get("type"), a.get("target")) != (step.action.type, step.action.target)]
            dump = step.model_dump()
            if k < len(acting):
                alt = acting[k]
                dump["action"] = {"type": alt["type"], "target": alt.get("target")}
                dump["rationale"] = str(alt.get("rationale") or dump["rationale"])
                changed = True
            swapped.append(dump)
        sig = _signature(swapped)
        if changed and sig not in seen:
            seen.add(sig)
            plans.append(CandidatePlan(plan_id=f"P{len(plans) + 1}", label=_label(swapped), source="every step replaced by an alternative of the planner", steps=swapped))
    return plans
