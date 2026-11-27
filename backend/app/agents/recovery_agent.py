"""Recovery Agent: forwards the action Safety approved to the recovery executor. Nothing else."""

from __future__ import annotations

from dataclasses import dataclass

from app.schemas.incident import IncidentRecord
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

    def __init__(self, executor: ExecutorClient) -> None:
        self._executor = executor

    async def run(self, incident: IncidentRecord) -> RecoveryRun:
        action = incident.proposed_action
        if incident.safety_decision != "approved" or action is None:
            raise RecoveryNotAuthorized(
                f"{incident.incident_id}: no approved action (safety_decision={incident.safety_decision})"
            )
        result = await self._executor.execute(action.type, action.target, incident.incident_id)
        return RecoveryRun(action.type, action.target, result)
