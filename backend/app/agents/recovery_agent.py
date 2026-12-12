"""Recovery Agent: forwards the action Safety approved to the recovery executor. Nothing else."""

from __future__ import annotations

from dataclasses import dataclass

from app.schemas.incident import IncidentRecord
from app.schemas.system import SystemConfig
from app.security.gate import ActionGate
from app.security.grant import new_action_id
from app.tools.executor_client import ExecutorClient, ExecutorResult


class RecoveryNotAuthorized(RuntimeError):
    """Raised when asked to act without a Safety approval."""


@dataclass
class RecoveryRun:
    action: str
    target: str | None
    result: ExecutorResult

    @property
    def succeeded(self) -> bool:
        return self.result.status == "executed"


class RecoveryAgent:
    name = "recovery"

    def __init__(self, executor: ExecutorClient, gate: ActionGate | None = None, system: SystemConfig | None = None) -> None:
        self._executor = executor
        self._gate = gate  # with a gate (always the case inside the Orchestrator) the stored decision alone is never enough
        self._system = system

    async def run(self, incident: IncidentRecord, round_: int = 1, action_id: str | None = None) -> RecoveryRun:
        action = incident.proposed_action
        if incident.safety_decision != "approved" or action is None:
            raise RecoveryNotAuthorized(
                f"{incident.incident_id}: no approved action (safety_decision={incident.safety_decision})"
            )
        grant = None
        if self._gate is not None:
            if self._system is None:
                raise RecoveryNotAuthorized(f"{incident.incident_id}: the action gate needs the system definition")
            if action_id is None and self._gate.signs:
                action_id = new_action_id()  # a grant is bound to one action id
            try:
                grant = self._gate.authorize(self._system, incident.incident_id, round_, action, action_id)
            except RuntimeError as exc:  # ActionDenied
                raise RecoveryNotAuthorized(str(exc)) from exc
        extra = {"grant": grant} if grant else {}  # the executor refuses an action without the gate's signed grant
        if action_id is None:
            result = await self._executor.execute(action.type, action.target, incident.incident_id, **extra)
        else:  # the id makes a repeated request recognisable to the executor
            result = await self._executor.execute(action.type, action.target, incident.incident_id, action_id, **extra)
        return RecoveryRun(action.type, action.target, result)
