"""Typed request and response models. Anything that does not fit them is rejected."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Action = Literal["restart", "rollback_config", "rollback_deployment", "no_action"]
Status = Literal["executed", "noop", "rejected", "failed"]

CONTAINER_NAME = r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}$"


class ActionRequest(BaseModel):
    """e.g. ``{"action": "restart", "target": "demo-redis", "incident_id": "INC-001"}``. No other fields."""

    model_config = ConfigDict(extra="forbid")

    action: Action
    target: str | None = Field(None, pattern=CONTAINER_NAME)
    incident_id: str | None = Field(None, pattern=r"^INC-\d+$")
    action_id: str | None = Field(None, pattern=r"^ACT-[A-Za-z0-9-]{6,40}$", description="Unique id of this attempt: a repeated id is never executed twice.")


class ActionResult(BaseModel):
    request_id: int
    status: Status
    action: str | None
    target: str | None
    detail: str


class ContainerInfo(BaseModel):
    name: str
    exists: bool
    managed: bool  # carries the faultproof.managed=true label
    in_allow_list: bool  # appears as a service container in a systems/*.yaml definition
    running: bool | None = None  # read-only: is it running right now (None = unknown)
    oom_killed: bool | None = None  # read-only: the kernel killed it for exceeding its memory limit (Docker's State.OOMKilled of its last run)
    exit_code: int | None = None  # read-only: exit code of its last run (137 = killed)


class AuditRecord(BaseModel):
    id: int
    received_at: str
    action: str | None
    target: str | None
    incident_id: str | None
    status: str
    detail: str
    action_id: str | None = None


class ActionLookup(BaseModel):
    """Answer to "what happened to action X?": ``found`` is False when this executor never received it."""

    action_id: str
    found: bool
    status: str | None = None
    detail: str = ""
    action: str | None = None
    target: str | None = None
