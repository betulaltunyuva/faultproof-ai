"""Recovery Agent: forwards the action Safety approved to the recovery executor. Nothing else."""

from __future__ import annotations

from dataclasses import dataclass

from app.schemas.incident import IncidentRecord
from app.schemas.system import SystemConfig
from app.security.gate import ActionGate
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
        if self._gate is not None:
            if self._system is None:
                raise RecoveryNotAuthorized(f"{incident.incident_id}: the action gate needs the system definition")
            try:
                self._gate.authorize(self._system, incident.incident_id, round_, action)
            except RuntimeError as exc:  # ActionDenied
                raise RecoveryNotAuthorized(str(exc)) from exc
        if action_id is None:
            result = await self._executor.execute(action.type, action.target, incident.incident_id)
        else:  # the id makes a repeated request recognisable to the executor
            result = await self._executor.execute(action.type, action.target, incident.incident_id, action_id)
        return RecoveryRun(action.type, action.target, result)
