"""HTTP client for the recovery executor: the only way the agents can cause an action.

Agents never touch Docker or a shell. They send typed requests to the executor, which re-checks them.
"""

from __future__ import annotations

from typing import Literal

import httpx
from pydantic import BaseModel, ValidationError

from app.reliability.runtime import DEPS, beat
from app.security.grant import GRANT_HEADER


class ExecutorUnavailable(RuntimeError):
    """The executor could not be reached or answered with something unusable."""


class ContainerInfo(BaseModel):
    name: str
    exists: bool
    managed: bool
    in_allow_list: bool
    running: bool | None = None  # None = the executor could not tell
    oom_killed: bool | None = None  # the kernel killed the container for exceeding its memory limit (read-only Docker state; None = unknown)
    exit_code: int | None = None  # exit code of its last run (137 = killed)


class ExecutorResult(BaseModel):
    request_id: int
    status: Literal["executed", "noop", "rejected", "failed"]
    action: str | None = None
    target: str | None = None
    detail: str = ""


class ActionLookup(BaseModel):
    """What the executor knows about one action id (``found`` False = it never received that request)."""

    action_id: str
    found: bool
    status: str | None = None
    detail: str = ""


class ExecutorClient:
    def __init__(self, http: httpx.AsyncClient, base_url: str, action_timeout_s: float = 60.0) -> None:
        self._http = http
        self._base_url = base_url.rstrip("/")
        self._action_timeout_s = action_timeout_s  # a restart can take longer than the default HTTP timeout

    async def health(self) -> bool:
        """Read-only reachability check (never an action)."""
        try:
            resp = await self._http.get(f"{self._base_url}/health")
            resp.raise_for_status()
            return True
        except httpx.HTTPError as exc:
            raise ExecutorUnavailable(f"cannot reach the executor: {type(exc).__name__}") from exc

    async def container_info(self, name: str) -> ContainerInfo:
        try:
            resp = await self._http.get(f"{self._base_url}/containers/{name}")
            resp.raise_for_status()
            info = ContainerInfo.model_validate(resp.json())
            DEPS.success("executor")
            beat()
            return info
        except (httpx.HTTPError, ValueError, ValidationError) as exc:
            DEPS.failure("executor", type(exc).__name__)
            raise ExecutorUnavailable(f"cannot query the executor: {type(exc).__name__}") from exc

    async def action_status(self, action_id: str) -> ActionLookup:
        """Read-only lookup used to find out whether an action of an interrupted run was ever carried out."""
        try:
            resp = await self._http.get(f"{self._base_url}/actions/{action_id}")
            resp.raise_for_status()
            found = ActionLookup.model_validate(resp.json())
            DEPS.success("executor")
            beat()
            return found
        except (httpx.HTTPError, ValueError, ValidationError) as exc:
            DEPS.failure("executor", type(exc).__name__)
            raise ExecutorUnavailable(f"cannot query the executor: {type(exc).__name__}") from exc

    async def execute(self, action: str, target: str | None, incident_id: str, action_id: str | None = None, grant: str | None = None) -> ExecutorResult:
        """``grant`` is the ActionGate's signed authorisation for exactly this action id; without it the executor refuses (403, "rejected")."""
        body = {"action": action, "target": target, "incident_id": incident_id, **({"action_id": action_id} if action_id else {})}
        try:
            headers = {GRANT_HEADER: grant} if grant else None
            resp = await self._http.post(f"{self._base_url}/actions", json=body, headers=headers, timeout=self._action_timeout_s)
            if resp.status_code not in (200, 403, 422):
                resp.raise_for_status()
            result = ExecutorResult.model_validate(resp.json())
            DEPS.success("executor")
            beat()
            return result
        except (httpx.HTTPError, ValueError, ValidationError) as exc:
            DEPS.failure("executor", type(exc).__name__)
            raise ExecutorUnavailable(f"cannot reach the executor: {type(exc).__name__}") from exc
