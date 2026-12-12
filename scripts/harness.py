"""Shared helpers of the REAL (Docker) test scripts: start/stop the recovery executor, the backend and traffic; run a Chaos Lab experiment.

Test-harness code only: the agents never import it. It builds on ``app.experiments.stack`` (fault injection, reset, health checks).
Works on Windows and Linux (it only uses ``sys.executable`` and paths relative to the repository).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

from app.experiments import stack  # noqa: E402

PYTHON = sys.executable
TOXIPROXY = "http://127.0.0.1:8474"


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def systems_copy(target: Path, mutate: Callable[[dict[str, Any]], None] | None = None, only: list[str] | None = None) -> Path:
    """A copy of ``systems/`` (optionally only some files), each definition passed through ``mutate``."""
    target.mkdir(parents=True, exist_ok=True)
    for path in sorted((ROOT / "systems").glob("*.yaml")):
        if only and path.name not in only:
            continue
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        if mutate is not None:
            mutate(data)
        (target / path.name).write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return target


@dataclass
class Services:
    """The recovery executor, the backend (mock LLM by default) and background traffic, with their databases in one work folder.

    The backend can be killed hard and started again on the SAME databases (a crash), the executor stopped and started again.
    """

    api_port: int = 8000
    executor_port: int = 8200
    provider: str = "mock"
    systems_dir: Path | None = None
    extra_env: dict[str, str] = field(default_factory=dict)
    commerce_traffic: bool = True
    fileproc_traffic: bool = False
    approve_system: str | None = None  # TEST ONLY: plays the human operator for this system's approval requests
    workdir: Path = field(default_factory=lambda: Path(tempfile.mkdtemp(prefix="fp-acc-")))
    approved: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.api = f"http://127.0.0.1:{self.api_port}"
        self.executor = f"http://127.0.0.1:{self.executor_port}"
        self._backend: subprocess.Popen | None = None
        self._executor: subprocess.Popen | None = None
        self._traffic: subprocess.Popen | None = None
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    # --- processes ------------------------------------------------------------------------------------------------
    def start_executor(self) -> None:
        self._executor = subprocess.Popen(
            [PYTHON, "-m", "uvicorn", "executor.main:app", "--host", "127.0.0.1", "--port", str(self.executor_port), "--log-level", "warning"],
            cwd=ROOT / "recovery-executor", env={**os.environ, "EXECUTOR_AUDIT_DB": str(self.workdir / "audit.db")},
        )
        if not stack.wait_until(lambda: stack.http_ok(f"{self.executor}/health"), 60, 1.0):
            raise RuntimeError("the recovery executor did not start")

    def kill_executor(self) -> None:
        """A crash of the executor: no shutdown handler, a request in flight gets no answer (the audit database stays)."""
        if self._executor is not None:
            self._executor.kill()
            self._executor.wait(timeout=15)
            self._executor = None

    def stop_executor(self) -> None:
        if self._executor is not None:
            stack.terminate(self._executor)
            self._executor = None

    def backend_env(self) -> dict[str, str]:
        env = {
            **os.environ, "PYTHONPATH": str(ROOT / "backend"), "FAULTPROOF_DB_PATH": str(self.workdir / "lab.db"),
            "FAULTPROOF_MEMORY_DB": str(self.workdir / "memory.db"), "FAULTPROOF_EXECUTOR_URL": self.executor,
            "LLM_PROVIDER": self.provider, "FAULTPROOF_CHAOS_LAB": "1", **self.extra_env,
        }
        if self.systems_dir is not None:
            env["FAULTPROOF_SYSTEMS_DIR"] = str(self.systems_dir)
        if stack.http_ok(f"{TOXIPROXY}/version"):  # the Toxiproxy of compose.chaos.yaml is up: network scenarios become available
            env["FAULTPROOF_TOXIPROXY_URL"] = TOXIPROXY
        env.pop("FAULTPROOF_APPROVER_TOKEN", None)  # local requests are trusted; a token in the environment would make the scripted operator fail
        return env

    def start_backend(self) -> None:
        self._backend = subprocess.Popen(
            [PYTHON, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", str(self.api_port), "--log-level", "warning"],
            cwd=ROOT / "backend", env=self.backend_env(),
        )
        if not stack.wait_until(lambda: stack.http_ok(f"{self.api}/api/health"), 60, 1.0):
            raise RuntimeError("the backend did not start")

    def kill_backend(self) -> None:
        """A crash: no shutdown handler runs (the durable run must be taken over by the next start)."""
        if self._backend is not None:
            self._backend.kill()
            self._backend.wait(timeout=15)
            self._backend = None

    def start(self, warm_up_s: float = 25.0) -> "Services":
        self.start_executor()
        self.start_backend()
        if self.commerce_traffic:
            self._traffic = subprocess.Popen([PYTHON, str(ROOT / "scripts" / "traffic.py"), "--rate", "5", "--workers", "4"], cwd=ROOT, stdout=subprocess.DEVNULL)
        if self.fileproc_traffic:
            self._thread(self._fileproc_traffic)
        if self.approve_system:
            self._thread(self._approver)
        log(f"warming up ({warm_up_s:.0f} s) ...")
        time.sleep(warm_up_s)
        return self

    def stop(self) -> None:
        self._stop.set()
        if self._traffic is not None:
            stack.terminate(self._traffic)
            self._traffic = None
        if self._backend is not None:
            stack.terminate(self._backend)
            self._backend = None
        self.stop_executor()
        shutil.rmtree(self.workdir, ignore_errors=True)

    def __enter__(self) -> "Services":
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    # --- background helpers ---------------------------------------------------------------------------------------
    def _thread(self, target: Callable[[], None]) -> None:
        t = threading.Thread(target=target, daemon=True)
        t.start()
        self._threads.append(t)

    def _fileproc_traffic(self) -> None:
        with httpx.Client(timeout=8.0) as c:
            while not self._stop.is_set():
                try:
                    c.get("http://127.0.0.1:8400/process-test")
                except httpx.HTTPError:
                    pass
                time.sleep(0.4)

    def _approver(self) -> None:
        """TEST ONLY: approves the pending requests of ONE system (the isolated test stack), nothing else."""
        with httpx.Client(timeout=8.0) as c:
            while not self._stop.is_set():
                try:
                    for a in c.get(f"{self.api}/api/approvals", params={"status": "pending"}).json():
                        if c.get(f"{self.api}/api/incidents/{a['incident_id']}").json().get("system_id") != self.approve_system:
                            continue
                        r = c.post(f"{self.api}/api/approvals/{a['approval_id']}/approve", json={"decided_by": "acceptance-operator", "note": "scripted approval in the test stack"})
                        if r.status_code == 200:
                            self.approved.append(a["approval_id"])
                except Exception:  # noqa: BLE001 - the backend may be restarting
                    pass
                time.sleep(2)

    # --- reading ----------------------------------------------------------------------------------------------------
    def executor_requests(self, incident_id: str | None = None) -> list[dict[str, Any]]:
        params = {"incident_id": incident_id} if incident_id else {}
        return httpx.get(f"{self.executor}/requests", params=params, timeout=5.0).json()


def run_lab(client: httpx.Client, api: str, scenario_id: str, timeout_s: float, on_poll: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
    """Start one Chaos Lab experiment and wait for its end; returns the experiment detail (``report`` holds the outcome).

    On a timeout the experiment is stopped and the function waits until the lab is free again; ``detail['timed_out']`` is then True.
    """
    start = client.post(f"{api}/api/chaos/experiments", json={"scenario_id": scenario_id})
    if start.status_code != 202:
        return {"status": "refused", "error": f"start refused {start.status_code} {start.text[:150]}", "report": {}}
    eid = start.json()["experiment_id"]
    deadline = time.time() + timeout_s
    detail: dict[str, Any] = {}
    while time.time() < deadline:
        detail = client.get(f"{api}/api/chaos/experiments/{eid}").json()
        if on_poll is not None:
            on_poll(detail)
        if detail["status"] != "running":
            detail["experiment_id"] = eid
            return detail
        time.sleep(3)
    client.post(f"{api}/api/chaos/experiments/{eid}/stop")
    end = time.time() + 150  # the stop is asynchronous: wait until the lab is free, or the next experiment is refused
    while time.time() < end and client.get(f"{api}/api/chaos/experiments/{eid}").json()["status"] == "running":
        time.sleep(2)
    detail = client.get(f"{api}/api/chaos/experiments/{eid}").json()
    detail["timed_out"], detail["experiment_id"] = True, eid
    return detail


def recovery_actions(client: httpx.Client, api: str, incident_id: str | None) -> list[str]:
    """What the agents really did, e.g. ``["restart demo-redis (executed)"]``, read from the incident's recovery decisions."""
    if not incident_id:
        return []
    out: list[str] = []
    for d in client.get(f"{api}/api/incidents/{incident_id}/decisions").json():
        if d["agent"] != "recovery":
            continue
        o = d.get("output") or {}
        if isinstance(o.get("results"), list):
            results = o["results"]
        elif isinstance(o.get("executed"), dict):
            results = [o["executed"]]
        else:
            results = [o] if o.get("action") else []  # the executor's answer itself: {"action": "restart", "target": ..., "status": ...}
        for r in results:
            if not isinstance(r, dict):
                continue
            action, target = r.get("action"), r.get("target")
            if isinstance(action, dict):  # a planned action: {"type": ..., "target": ...}
                action, target = action.get("type"), target or action.get("target")
            out.append(f"{action} {target} ({r.get('status')})")
    return out
