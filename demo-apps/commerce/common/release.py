"""Release information of a demo service: which version is active, which one was active before, and how to switch.

This models a *deployment* inside the demo image: both versions (``RELEASE_VERSIONS``) are already part of the image, and activating one only
changes a small state file. The active version is stored in ``RELEASE_STATE_PATH`` (inside the container's writable layer, NOT a volume), so

* ``docker restart`` keeps the version that was active: restarting a service does NOT undo a bad deploy (on purpose);
* only a rollback (``POST /release/rollback``) or another activation changes it; re-creating the container resets it to the default.

Endpoints (every service of the system has them, next to ``/health``, ``/metrics`` and ``/logs``):

* ``GET /release``            -> ``{service, current, previous, history[], activated_at, available}``
* ``POST /release``           -> ``{"version": "1.5.0"}``: activate a version that exists in the image ("a deploy")
* ``POST /release/rollback``  -> go back to the previous version (409 when there is none)

Every change logs a WARNING ``release_activated`` and updates the Prometheus gauge ``app_release_info{service,version}`` (1 = active).
"""

from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from prometheus_client import Gauge
from pydantic import BaseModel, Field

RELEASE_INFO = Gauge("app_release_info", "1 for the release version that is active in this service, 0 for the others.", ["service", "version"])

DEFAULT_VERSION = os.getenv("RELEASE_DEFAULT_VERSION", "1.4.0")
VERSIONS = [v.strip() for v in os.getenv("RELEASE_VERSIONS", "1.4.0,1.5.0").split(",") if v.strip()]
STATE_PATH = os.getenv("RELEASE_STATE_PATH", "/app/state/release.json")
MAX_HISTORY = 50


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class UnknownVersion(ValueError):
    pass


class NoPreviousRelease(RuntimeError):
    pass


class ReleaseManager:
    def __init__(self, service: str, logger: Any, path: str = STATE_PATH, versions: list[str] | None = None, default: str = DEFAULT_VERSION) -> None:
        self.service, self._logger = service, logger
        self._path = Path(path)
        self.versions = list(versions or VERSIONS)
        self._lock = threading.RLock()
        self._state = self._load(default)
        self._publish()

    # --- state ---

    def _load(self, default: str) -> dict[str, Any]:
        try:
            state = json.loads(self._path.read_text(encoding="utf-8"))
            if state.get("current") in self.versions and isinstance(state.get("history"), list):
                return state
        except (OSError, ValueError):
            pass
        state = {"current": default, "previous": None, "activated_at": _now(), "history": [{"version": default, "activated_at": _now(), "deactivated_at": None, "reason": "initial"}]}
        self._save(state)
        return state

    def _save(self, state: dict[str, Any]) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(state), encoding="utf-8")
            os.replace(tmp, self._path)  # atomic: a restart never reads a half-written file
        except OSError:
            pass  # without a writable state file the version only lives as long as the process

    def _publish(self) -> None:
        for v in self.versions:
            RELEASE_INFO.labels(self.service, v).set(1 if v == self._state["current"] else 0)

    # --- reading ---

    @property
    def current(self) -> str:
        return str(self._state["current"])

    def info(self) -> dict[str, Any]:
        with self._lock:
            s = self._state
            return {"service": self.service, "current": s["current"], "previous": s["previous"], "activated_at": s["activated_at"], "history": list(s["history"]), "available": self.versions}

    # --- changing ---

    def _switch(self, version: str, reason: str) -> dict[str, Any]:
        s, now = self._state, _now()
        if s["history"] and s["history"][-1].get("deactivated_at") is None:
            s["history"][-1]["deactivated_at"] = now
        old = s["current"]
        s["previous"], s["current"], s["activated_at"] = old, version, now
        s["history"].append({"version": version, "activated_at": now, "deactivated_at": None, "reason": reason})
        s["history"] = s["history"][-MAX_HISTORY:]
        self._save(s)
        self._publish()
        self._logger.warning("release_activated", version=version, previous=old, reason=reason)
        return self.info()

    def activate(self, version: str, reason: str = "deploy") -> dict[str, Any]:
        if version not in self.versions:
            raise UnknownVersion(version)
        with self._lock:
            if version == self._state["current"]:
                return self.info()
            return self._switch(version, reason)

    def rollback(self) -> dict[str, Any]:
        with self._lock:
            previous = self._state["previous"]
            if not previous:
                raise NoPreviousRelease()
            return self._switch(str(previous), "rollback")


class DeployRequest(BaseModel):
    version: str = Field(pattern=r"^[0-9A-Za-z][0-9A-Za-z._-]{0,31}$")


def attach_release(app: FastAPI, service: str, logger: Any) -> ReleaseManager:
    manager = ReleaseManager(service, logger)
    app.state.release = manager

    @app.get("/release", tags=["release"])
    async def get_release() -> dict[str, Any]:
        return app.state.release.info()

    @app.post("/release", tags=["release"])
    async def deploy(body: DeployRequest) -> JSONResponse:
        try:
            return JSONResponse(app.state.release.activate(body.version))
        except UnknownVersion:
            return JSONResponse({"error": "unknown_version", "version": body.version, "available": app.state.release.versions}, status_code=422)

    @app.post("/release/rollback", tags=["release"])
    async def rollback() -> JSONResponse:
        try:
            return JSONResponse(app.state.release.rollback())
        except NoPreviousRelease:
            return JSONResponse({"error": "no_previous_release", "current": app.state.release.current}, status_code=409)

    return manager
