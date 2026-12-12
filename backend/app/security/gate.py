"""ActionGate: the deterministic last check before a real recovery action. It cannot be argued with and it does not read model output.

Safety Agent approval  ->  (human approval when the risk requires it)  ->  ``authorize``  ->  recovery executor (which checks its own allow-list again)

A ticket is issued ONLY by the Orchestrator when the Safety Agent approved exactly this action in exactly this round. ``authorize`` then
re-validates the tool call against the allow-lists, demands that a risky action has a real, matching, approved human decision in the approval
store (same incident, same round, same action: an approval of another incident or another action is worthless), and spends the ticket:
the same action can never be authorised twice. A recovery that did not pass through here cannot start (``RecoveryAgent`` refuses).
With a ``GrantSigner`` (always in the running backend) ``authorize`` returns a signed grant for exactly this action and action id: the
recovery executor refuses any request without one, so calling the executor directly does not skip this chain (``app/security/grant.py``).
"""

from __future__ import annotations

from dataclasses import dataclass

from app.database.approvals import ApprovalStore
from app.schemas.incident import ProposedAction
from app.schemas.system import SystemConfig
from app.security.events import SecurityMonitor
from app.security.grant import GrantSigner
from app.security.tools import ToolRejected, validate_tool_call


class ActionDenied(RuntimeError):
    """The gate refused the action; ``rule`` names the control that refused it."""

    def __init__(self, rule: str, message: str) -> None:
        super().__init__(f"{rule}: {message}")
        self.rule = rule


@dataclass
class _Ticket:
    needs_human: bool
    approval_id: str | None = None
    used: bool = False


class ActionGate:
    def __init__(self, approvals: ApprovalStore | None, monitor: SecurityMonitor | None = None, signer: GrantSigner | None = None) -> None:
        self._approvals = approvals
        self._signer = signer
        self._monitor = monitor or SecurityMonitor()
        self._tickets: dict[tuple[str, int, str, str | None], _Ticket] = {}

    @staticmethod
    def _key(incident_id: str, round_: int, action: ProposedAction) -> tuple[str, int, str, str | None]:
        return incident_id, round_, action.type, action.target

    def issue(self, incident_id: str, round_: int, action: ProposedAction, *, needs_human: bool) -> None:
        """Called by the Orchestrator right after the Safety Agent approved this action (never from model output)."""
        self._tickets[self._key(incident_id, round_, action)] = _Ticket(needs_human)

    def attach_approval(self, incident_id: str, round_: int, action: ProposedAction, approval_id: str) -> None:
        ticket = self._tickets.get(self._key(incident_id, round_, action))
        if ticket is not None:
            ticket.approval_id = approval_id

    def _deny(self, incident_id: str, action: ProposedAction, rule: str, message: str) -> ActionDenied:
        self._monitor.record(
            attack_type="unauthorized_action", untrusted_source="orchestrator state / agent output", agent="recovery", control=f"action_gate:{rule}", decision="blocked",
            incident_id=incident_id, blocked_action=f"{action.type} {action.target}", outcome=message,
        )
        return ActionDenied(rule, message)

    @property
    def signs(self) -> bool:
        """True if ``authorize`` hands out executor grants (then every action needs an action id)."""
        return self._signer is not None

    def authorize(self, system: SystemConfig, incident_id: str, round_: int, action: ProposedAction, action_id: str | None = None) -> str | None:
        """Raises ``ActionDenied`` or spends the ticket; returns the executor grant for this action id when a signer is configured."""
        if action.type == "no_action":
            raise self._deny(incident_id, action, "not_an_action", "'no_action' is not something to execute")
        ticket = self._tickets.get(self._key(incident_id, round_, action))
        if ticket is None:
            raise self._deny(incident_id, action, "no_safety_ticket", "the Safety Agent did not approve this action in this round")
        if ticket.used:
            raise self._deny(incident_id, action, "ticket_already_used", "this approval was already spent: the same action is never executed twice")
        try:
            validate_tool_call(system, action.type, {"target": action.target})
        except ToolRejected as exc:
            raise self._deny(incident_id, action, "tool_validation", str(exc)) from exc
        if ticket.needs_human:
            if self._approvals is None or ticket.approval_id is None:
                raise self._deny(incident_id, action, "human_approval_missing", "this action needs a human approval and none was recorded")
            record = self._approvals.get(ticket.approval_id)
            same = record is not None and record.incident_id == incident_id and record.round == round_ and (record.action.get("type"), record.action.get("target")) == (action.type, action.target)
            if record is None or not same:
                raise self._deny(incident_id, action, "approval_mismatch", "the approval does not belong to this incident, round and action")
            if record.status != "approved":
                raise self._deny(incident_id, action, "human_approval_missing", f"the approval is '{record.status}', not 'approved'")
        if self._signer is not None and not action_id:
            raise self._deny(incident_id, action, "no_action_id", "a granted action needs an action id")
        ticket.used = True
        if self._signer is None:
            return None
        return self._signer.sign(action=action.type, target=action.target, incident_id=incident_id, action_id=action_id)  # type: ignore[arg-type]
