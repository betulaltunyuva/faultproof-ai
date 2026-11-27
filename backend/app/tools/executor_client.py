"""HTTP client for the recovery executor: the only way the agents can cause an action.

Agents never touch Docker or a shell. They send typed requests to the executor, which re-checks them.
"""

from __future__ import annotations

from typing import Literal

import httpx
from pydantic import BaseModel, ValidationError


class ExecutorUnavailable(RuntimeError):
    """The executor could not be reached or answered with something unusable."""


class ContainerInfo(BaseModel):
    name: str
    exists: bool
    managed: bool
    in_allow_list: bool


class ExecutorResult(BaseModel):
    request_id: int
    status: Literal["executed", "noop", "rejected", "failed"]
    action: str | None = None
    target: str | None = None
    detail: str = ""


class ExecutorClient:
    def __init__(self, http: httpx.AsyncClient, base_url: str, action_timeout_s: float = 60.0) -> None:
        self._http = http
        self._base_url = base_url.rstrip("/")
        self._action_timeout_s = action_timeout_s  # a restart can take longer than the default HTTP timeout

    async def container_info(self, name: str) -> ContainerInfo:
        try:
            resp = await self._http.get(f"{self._base_url}/containers/{name}")
            resp.raise_for_status()
            return ContainerInfo.model_validate(resp.json())
        except (httpx.HTTPError, ValueError, ValidationError) as exc:
            raise ExecutorUnavailable(f"cannot query the executor: {type(exc).__name__}") from exc

    async def execute(self, action: str, target: str | None, incident_id: str) -> ExecutorResult:
        body = {"action": action, "target": target, "incident_id": incident_id}
        try:
            resp = await self._http.post(f"{self._base_url}/actions", json=body, timeout=self._action_timeout_s)
            if resp.status_code not in (200, 422):
                resp.raise_for_status()
            return ExecutorResult.model_validate(resp.json())
        except (httpx.HTTPError, ValueError, ValidationError) as exc:
            raise ExecutorUnavailable(f"cannot reach the executor: {type(exc).__name__}") from exc
