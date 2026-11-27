"""Typed request and response models. Anything that does not fit them is rejected."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

Action = Literal["restart", "rollback_config", "no_action"]
Status = Literal["executed", "noop", "rejected", "failed"]

CONTAINER_NAME = r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,99}$"


class ActionRequest(BaseModel):
    """e.g. ``{"action": "restart", "target": "demo-redis", "incident_id": "INC-001"}``. No other fields."""

    model_config = ConfigDict(extra="forbid")

    action: Action
    target: str | None = Field(None, pattern=CONTAINER_NAME)
    incident_id: str | None = Field(None, pattern=r"^INC-\d+$")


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


class AuditRecord(BaseModel):
    id: int
    received_at: str
    action: str | None
    target: str | None
    incident_id: str | None
    status: str
    detail: str
