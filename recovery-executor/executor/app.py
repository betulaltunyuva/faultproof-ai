"""Recovery executor: typed requests in, a few allow-listed Docker/HTTP actions out.

Rules (checked here again even when the Safety Agent already approved):
* every action needs a grant signed by the backend after its action gate let it through (``executor/grant.py``): a direct call that
  skipped Safety and approval is refused; the grant names the incident, action id, action and target and expires within a minute;
* an action id is reserved atomically (``AuditLog.begin_once``): the same id, and so the same grant, is carried out at most once,
  even when two requests arrive at the same moment;
* only ``restart``, ``rollback_config``, ``rollback_deployment`` and ``no_action``; the request model forbids extra fields;
* the target must be a service container in ``systems/*.yaml`` whose ``allowed_actions`` lists the action;
* the container must exist and carry the label ``faultproof.managed=true``;
* ``no_action`` does nothing; ``rollback_config`` only resets the service's own ``/chaos`` settings; ``rollback_deployment`` only calls
  ``POST <release_url>/rollback`` of that service (its own release endpoint, from the system definition) and then reads ``GET <release_url>`` to check
  that the previous release is active. It never replaces an image, re-creates a container or runs compose.
There is no endpoint that runs commands. Every request is written to the audit log with its outcome.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from executor.audit import AuditLog
from executor.docker_ops import DockerError, DockerOps, DockerSdkOps
from executor.grant import GRANT_HEADER, GrantVerifier, load_or_create_key
from executor.models import CONTAINER_NAME, ActionLookup, ActionRequest, ActionResult, AuditRecord, ContainerInfo
from executor.policy import MANAGED_LABEL, Policy

REPO_ROOT = Path(__file__).resolve().parents[2]


class RecoveryExecutor:
    def __init__(self, policy: Policy, docker: DockerOps, audit: AuditLog, http: httpx.Client, grants: GrantVerifier) -> None:
        self.policy = policy
        self.docker = docker
        self.audit = audit
        self.http = http
        self.grants = grants

    def container_info(self, name: str) -> ContainerInfo:
        labels = self.docker.labels(name)
        return ContainerInfo(
            name=name,
            exists=labels is not None,
            managed=(labels or {}).get(MANAGED_LABEL) == "true",
            in_allow_list=self.policy.lookup(name) is not None,
            running=self._running(name, labels),
            **self._exit_state(name, labels),
        )

    def _exit_state(self, name: str, labels: dict[str, str] | None) -> dict[str, object]:
        reader = getattr(self.docker, "exit_state", None)  # optional read-only capability of the Docker layer
        if labels is None or reader is None:
            return {}
        state = reader(name)
        return {} if state is None else {"oom_killed": state[0], "exit_code": state[1]}

    def _running(self, name: str, labels: dict[str, str] | None) -> bool | None:
        status = getattr(self.docker, "status", None)  # optional read-only capability of the Docker layer
        if labels is None or status is None:
            return None
        return status(name) == "running"

    def handle(self, request: ActionRequest, grant: str | None = None) -> ActionResult:
        refused = self.grants.check(grant, request)
        if refused is not None:
            return self.refuse(request, refused)
        request_id, earlier = self.audit.begin_once(request.action, request.target, request.incident_id, request.action_id)  # type: ignore[arg-type]  # check() demands an id
        if earlier is not None:
            # the same attempt arrived twice (a retry after a lost answer, a resumed run): it is never carried out a second time
            detail = f"duplicate action_id {request.action_id}: not executed again (the first request ended as '{earlier.status}')"
            self.audit.finish(request_id, "noop", detail)
            return ActionResult(request_id=request_id, status="noop", action=request.action, target=request.target, detail=detail)
        try:
            status, detail = self._decide_and_act(request)
        except DockerError as exc:
            status, detail = "failed", f"docker error: {exc}"
        except Exception as exc:  # noqa: BLE001 - nothing may escape without an audit entry
            status, detail = "failed", f"unexpected error: {type(exc).__name__}"
        self.audit.finish(request_id, status, detail)
        return ActionResult(request_id=request_id, status=status, action=request.action, target=request.target, detail=detail)  # type: ignore[arg-type]

    def refuse(self, request: ActionRequest, reason: str) -> ActionResult:
        """Audited, but it does NOT reserve the action id: a request without a valid grant cannot use up the id of a real one."""
        request_id = self.audit.begin(request.action, request.target, request.incident_id, request.action_id)
        self.audit.finish(request_id, "rejected", reason)
        return ActionResult(request_id=request_id, status="rejected", action=request.action, target=request.target, detail=reason)

    def _decide_and_act(self, request: ActionRequest) -> tuple[str, str]:
        if request.action == "no_action":
            return "noop", "no_action requested; nothing was changed"
        if not request.target:
            return "rejected", f"{request.action} needs a target container"

        allowed = self.policy.lookup(request.target)
        if allowed is None:
            return "rejected", f"'{request.target}' is not a service container in any system definition"
        if request.action not in allowed.actions:
            return "rejected", f"action '{request.action}' is not in allowed_actions of service '{allowed.service_id}'"

        labels = self.docker.labels(request.target)
        if labels is None:
            return "rejected", f"container '{request.target}' does not exist"
        if labels.get(MANAGED_LABEL) != "true":
            return "rejected", f"container '{request.target}' is not managed (label {MANAGED_LABEL}=true is missing)"

        if request.action == "restart":
            state = self.docker.restart(request.target)
            if state != "running":
                return "failed", f"restarted '{request.target}' but its status is '{state}'"
            return "executed", f"restarted '{request.target}'; status is running"
        if request.action == "rollback_deployment":
            return self._rollback_deployment(request.target, allowed.release_url)
        return self._rollback_config(request.target, allowed.base_url)

    def _rollback_deployment(self, container: str, release_url: str | None) -> tuple[str, str]:
        """Go back to the previous release through the service's own release endpoint, then check that it really is the active one."""
        if not release_url:
            return "rejected", f"'{container}' has no release_url in its system definition, so there is no release to roll back"
        try:
            before = self.http.get(release_url)
            before.raise_for_status()
            doc = before.json()
            current, expected = doc.get("current"), doc.get("previous")
            if not expected:
                return "failed", f"'{container}' has no previous release (it runs {current}): nothing to go back to"
            self.http.post(f"{release_url}/rollback").raise_for_status()
            after = self.http.get(release_url)
            after.raise_for_status()
            now = after.json().get("current")
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            return "failed", f"could not roll back the release of '{container}': {type(exc).__name__}"
        if now != expected:
            return "failed", f"'{container}' runs release {now} after the rollback, expected {expected}"
        return "executed", f"rolled '{container}' back from release {current} to {now} (verified through {release_url})"

    def _rollback_config(self, container: str, base_url: str | None) -> tuple[str, str]:
        if not base_url:
            return "rejected", f"'{container}' has no base_url, so there is no configuration to roll back"
        try:
            resp = self.http.delete(f"{base_url}/chaos")
            resp.raise_for_status()
            current = self.http.get(f"{base_url}/chaos").json()
        except (httpx.HTTPError, ValueError) as exc:
            return "failed", f"could not reset the test configuration of '{container}': {type(exc).__name__}"
        if current.get("error_rate") or current.get("latency_ms"):
            return "failed", f"test configuration of '{container}' is still active: {current}"
        return "executed", f"reset the test/fault-injection configuration of '{container}' (/chaos is now empty)"


def create_app(
    policy: Policy | None = None,
    docker: DockerOps | None = None,
    audit: AuditLog | None = None,
    http: httpx.Client | None = None,
    grants: GrantVerifier | None = None,
) -> FastAPI:
    systems_dir = Path(os.getenv("EXECUTOR_SYSTEMS_DIR") or REPO_ROOT / "systems")
    executor = RecoveryExecutor(
        policy or Policy.from_directory(systems_dir),
        docker or DockerSdkOps(),
        audit or AuditLog(os.getenv("EXECUTOR_AUDIT_DB") or REPO_ROOT / "executor_audit.db"),
        http or httpx.Client(timeout=5.0),
        grants or GrantVerifier(load_or_create_key(REPO_ROOT / ".executor_key")),
    )
    app = FastAPI(title="FaultProof recovery executor", version="0.1.0")
    app.state.executor = executor

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/actions")
    async def actions(request: Request) -> JSONResponse:
        # Only JSON bodies. A web page can send a "simple" cross-site POST (text/plain, no CORS
        # preflight) to 127.0.0.1; insisting on application/json makes the browser block that.
        content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
        if content_type != "application/json":
            request_id = executor.audit.begin(None, None, None)
            detail = "unsupported content type: requests must be application/json"
            executor.audit.finish(request_id, "rejected", detail)
            return JSONResponse(
                {"request_id": request_id, "status": "rejected", "action": None, "target": None, "detail": detail},
                status_code=415,
            )
        raw: object = None
        try:
            raw = await request.json()
            parsed = ActionRequest.model_validate(raw)
        except (ValueError, ValidationError) as exc:
            # Malformed or untyped requests are refused, but still audited.
            fields = raw if isinstance(raw, dict) else {}
            request_id = executor.audit.begin(
                str(fields.get("action"))[:40] if fields.get("action") is not None else None,
                str(fields.get("target"))[:100] if fields.get("target") is not None else None,
                None,
            )
            detail = f"malformed request: {type(exc).__name__}"
            executor.audit.finish(request_id, "rejected", detail)
            return JSONResponse(
                {"request_id": request_id, "status": "rejected", "action": None, "target": None, "detail": detail},
                status_code=422,
            )
        grant = request.headers.get(GRANT_HEADER)
        refused = executor.grants.check(grant, parsed)
        if refused is not None:
            return JSONResponse(executor.refuse(parsed, refused).model_dump(), status_code=403)
        return JSONResponse(executor.handle(parsed, grant).model_dump())

    @app.get("/actions/{action_id}")
    def action_lookup(action_id: str) -> ActionLookup:
        """Read-only: what became of an action id? Used by the backend to find out what a run that died mid-recovery had done."""
        if not re.fullmatch(r"ACT-[A-Za-z0-9-]{6,40}", action_id):
            raise HTTPException(status_code=422, detail="invalid action id")
        record = executor.audit.find_by_action_id(action_id)
        if record is None:
            return ActionLookup(action_id=action_id, found=False)
        return ActionLookup(action_id=action_id, found=True, status=record.status, detail=record.detail, action=record.action, target=record.target)

    @app.get("/containers/{name}", response_model_exclude_none=True)  # `running` is left out when the Docker layer cannot tell
    def container(name: str) -> ContainerInfo:
        if not re.fullmatch(CONTAINER_NAME, name):
            raise HTTPException(status_code=422, detail="invalid container name")
        try:
            return executor.container_info(name)
        except DockerError as exc:
            raise HTTPException(status_code=503, detail=f"docker unavailable: {exc}") from exc

    @app.get("/requests")
    def requests_log(incident_id: str | None = None, limit: int = 200) -> list[AuditRecord]:
        return executor.audit.list(incident_id=incident_id, limit=max(1, min(limit, 1000)))

    return app
