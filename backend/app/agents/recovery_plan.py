"""Turns one planning answer per fault into an ordered, traceable multi-step recovery plan. Deterministic, no LLM.

* the same action on the same target for two faults becomes ONE step that covers both (never executed twice);
* a fault whose service depends on another fault's root cause waits for it (what others depend on is repaired first);
* each step records its reason, its target, its expected impact and which OTHER faults its target touches;
* a fault the model chose not to act on, or whose planning failed, gets no step and stays "needs attention": nothing is guessed.

Steps always run one after the other, never in parallel: that is the safe default for actions that can disturb each other.
"""

from __future__ import annotations

from typing import Any

import networkx as nx

from app.schemas.analysis import MultiPlan, PlanStep
from app.schemas.incident import FaultState
from app.schemas.system import SystemConfig
from app.tools.dependency_graph import build_dependency_graph, dependents_of


def build_plan(system: SystemConfig, faults: list[FaultState], answers: dict[str, Any]) -> MultiPlan:
    """``answers``: fault id -> a PlanningRun-like object (``proposed_action``, ``options``) or an error string."""
    graph = build_dependency_graph(system)
    by_target = {s.container: s for s in system.services if s.container}
    plan = MultiPlan()
    by_action: dict[tuple[str, str | None], PlanStep] = {}
    number = 0
    for fault in faults:
        if fault.fault_id not in answers:
            if fault.status != "recovered":
                plan.unplanned[fault.fault_id] = "not handled in this analysis (limit reached or already repaired)"
            continue
        answer = answers[fault.fault_id]
        if isinstance(answer, str):
            plan.unplanned[fault.fault_id] = f"no plan could be made: {answer}"
            continue
        action = answer.proposed_action
        if action.type == "no_action":
            plan.unplanned[fault.fault_id] = "planning chose not to intervene automatically: a person should look"
            continue
        key = (action.type, action.target)
        if key in by_action:
            by_action[key].fault_ids.append(fault.fault_id)
            plan.notes.append(f"{fault.fault_id} shares the step '{action.type} {action.target}' with {by_action[key].fault_ids[0]}: it runs once")
            continue
        number += 1
        options = answer.options
        step = PlanStep(
            step_id=f"S{number}",
            fault_ids=[fault.fault_id],
            action=action,
            rationale=str(options[0].get("rationale", "")) if options else "",
            alternatives=[{k: o.get(k) for k in ("type", "target", "rationale", "allowed_by_system", "history_warning")} for o in options[1:]],
        )
        by_action[key] = step
        plan.steps.append(step)

    fault_by_id = {f.fault_id: f for f in faults}
    step_of_fault = {fid: s.step_id for s in plan.steps for fid in s.fault_ids}
    for step in plan.steps:
        waits = {step_of_fault[d] for fid in step.fault_ids for d in fault_by_id[fid].depends_on if d in step_of_fault}
        step.depends_on = sorted(waits - {step.step_id})
        service = by_target.get(step.action.target or "")
        if service is None:
            continue
        dependents = dependents_of(graph, service.id)
        for other in faults:
            if other.fault_id in step.fault_ids:
                continue
            if other.root_cause in dependents or service.id in other.affected_services:
                step.also_affects.append(other.fault_id)
        step.expected_impact = (
            f"{step.action.type} of '{service.id}' interrupts it briefly"
            + (f"; {sorted(dependents)} see errors meanwhile" if dependents else "")
            + (f"; it also touches {step.also_affects}, which are separate faults and are NOT fixed by it" if step.also_affects else "")
        )

    # order: dependencies first (topological), otherwise the order of the faults
    dag = nx.DiGraph()
    for step in plan.steps:
        dag.add_node(step.step_id)
        for d in step.depends_on:
            dag.add_edge(d, step.step_id)
    try:
        order = list(nx.lexicographical_topological_sort(dag, key=lambda sid: int(sid[1:])))
    except nx.NetworkXUnfeasible:  # cannot happen with a dependency DAG; if it did, run nothing out of order
        plan.notes.append("the steps depend on each other in a cycle: no automatic execution")
        plan.unplanned.update({fid: "cyclic dependency between steps" for s in plan.steps for fid in s.fault_ids})
        plan.steps = []
        return plan
    plan.steps = sorted(plan.steps, key=lambda s: order.index(s.step_id))
    return plan
