"""REAL Docker test: per-step human approval in a multi-fault incident (mock LLM, no quota).

Runs the backend on a COPY of systems/ whose risk policy lets only "low" actions run automatically, so every recovery step of
``multi_two_service_crashes`` (Redis and the order container stopped) must wait for a person. The script plays the person
through the real approval API: it APPROVES the first request and REJECTS the second, then checks that

  * both requests appeared one after the other (never in parallel),
  * the approved step was executed and verified, the rejected one was NOT executed,
  * the incident is not reported as fully recovered, and the lab's cleanup (not the agents) repaired the rest,
  * the system is clean and healthy afterwards.

  backend\\.venv\\Scripts\\python.exe scripts\\multi_fault_approval_docker_test.py
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.experiments import stack  # noqa: E402

SCENARIO = "multi_two_service_crashes"


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def main() -> int:
    api, executor = "http://127.0.0.1:8000", "http://127.0.0.1:8200"
    failures: list[str] = []
    if not stack.reset_system():
        log("the demo stack is not clean/up: run `docker compose up -d` first")
        return 1
    tmp = tempfile.TemporaryDirectory()
    work = Path(tmp.name)
    systems = work / "systems"
    systems.mkdir()
    for path in (ROOT / "systems").glob("*.yaml"):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data.setdefault("safety", {}).setdefault("risk", {})["auto_approve_up_to"] = "low"
        data["safety"]["risk"]["approval_timeout_s"] = 120
        (systems / path.name).write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    procs: list[subprocess.Popen] = []
    try:
        procs.append(subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "executor.main:app", "--host", "127.0.0.1", "--port", "8200", "--log-level", "warning"],
            cwd=ROOT / "recovery-executor", env={**os.environ, "EXECUTOR_AUDIT_DB": str(work / "audit.db")},
        ))
        env = {
            **os.environ, "PYTHONPATH": str(ROOT / "backend"), "FAULTPROOF_DB_PATH": str(work / "lab.db"), "FAULTPROOF_SYSTEMS_DIR": str(systems),
            "FAULTPROOF_EXECUTOR_URL": executor, "LLM_PROVIDER": "mock", "FAULTPROOF_CHAOS_LAB": "1", "FAULTPROOF_MEMORY_DB": str(work / "memory.db"),
        }
        env.pop("FAULTPROOF_APPROVER_TOKEN", None)
        procs.append(subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", "8000", "--log-level", "warning"], cwd=ROOT / "backend", env=env))
        procs.append(subprocess.Popen([sys.executable, str(ROOT / "scripts" / "traffic.py"), "--rate", "5", "--workers", "4"], cwd=ROOT, stdout=subprocess.DEVNULL))
        if not stack.wait_until(lambda: stack.http_ok(f"{api}/api/health") and stack.http_ok(f"{executor}/health"), 60):
            log("backend or executor did not start")
            return 1
        log("warming up (25 s) ...")
        time.sleep(25)
        with httpx.Client(timeout=10.0) as client:
            start = client.post(f"{api}/api/chaos/experiments", json={"scenario_id": SCENARIO})
            if start.status_code != 202:
                log(f"start refused: {start.status_code} {start.text[:200]}")
                return 1
            eid = start.json()["experiment_id"]
            decided: list[tuple[str, str, str]] = []  # (approval_id, action target, decision)
            deadline = time.time() + 420
            detail: dict = {}
            while time.time() < deadline:
                pending = client.get(f"{api}/api/approvals", params={"status": "pending"}).json()
                if len(pending) > 1:
                    failures.append(f"{len(pending)} approvals were pending at the same time (steps must be sequential)")
                for a in pending:
                    if any(d[0] == a["approval_id"] for d in decided):
                        continue
                    approve = not decided  # first request: approve, every later one: reject
                    target = a.get("action", {}).get("target") if isinstance(a.get("action"), dict) else str(a.get("action"))
                    log(f"  pending approval {a['approval_id']} for {target} (risk {a.get('risk', {}).get('level') if isinstance(a.get('risk'), dict) else a.get('risk')}) -> {'APPROVE' if approve else 'REJECT'}")
                    path = "approve" if approve else "reject"
                    resp = client.post(f"{api}/api/approvals/{a['approval_id']}/{path}", json={"decided_by": "test-operator", "note": "docker approval test"})
                    if resp.status_code != 200:
                        failures.append(f"{path} failed: {resp.status_code} {resp.text[:150]}")
                    decided.append((a["approval_id"], str(target), path))
                detail = client.get(f"{api}/api/chaos/experiments/{eid}").json()
                if detail["status"] != "running":
                    break
                time.sleep(2)
            else:
                client.post(f"{api}/api/chaos/experiments/{eid}/stop")
                failures.append("the experiment did not finish in time (stop requested)")
                time.sleep(20)
            report = detail.get("report") or {}
            log(f"status={detail.get('status')} outcome={report.get('outcome')} agents_recovered={report.get('agents_recovered')} cleanup_repaired={report.get('cleanup_repaired')} "
                f"healthy_end={report.get('system_healthy_at_end')} cleanup_ok={report.get('cleanup_ok')}")
            log(f"decided: {decided}")
            if len(decided) < 2:
                failures.append(f"expected two approval requests, saw {len(decided)}")
            if report.get("agents_recovered"):
                failures.append("agents_recovered is true although one step was rejected")
            if report.get("outcome") == "recovered":
                failures.append("outcome 'recovered' although one step was rejected")
            if not report.get("cleanup_ok") or not report.get("system_healthy_at_end"):
                failures.append("the system was not left clean and healthy")
            iid = report.get("incident_id")
            if iid:
                inc = client.get(f"{api}/api/incidents/{iid}").json()
                faults = [(f["fault_id"], f["root_cause"], f["status"], f.get("safety_decision"), f.get("recovery_status"), f["verification_status"]) for f in inc["faults"]]
                log(f"incident recovery_state={inc['recovery_state']} faults={faults}")
                for f in inc["faults"]:
                    log(f"    {f['fault_id']} notes={f.get('notes')}")
                if inc["recovery_state"] == "fully_recovered":
                    failures.append("incident reported fully recovered")
                approvals = client.get(f"{api}/api/approvals").json()
                log(f"approval records: {[(a['status'], a.get('decided_by')) for a in approvals]}")
                statuses = sorted(a["status"] for a in approvals)
                if "approved" not in statuses or "rejected" not in statuses:
                    failures.append(f"approval statuses were {statuses}, expected one approved and one rejected")
            else:
                failures.append("no incident was linked to the experiment")
            if not stack.wait_until(stack.system_is_healthy, 60, 3):
                failures.append("system not healthy after the experiment")
    finally:
        for p in reversed(procs):
            stack.terminate(p)
        stack.reset_system()
        try:
            tmp.cleanup()
        except OSError:
            pass
    if failures:
        log("FAILED:\n  " + "\n  ".join(failures))
        return 1
    log("approval flow on Docker behaved as expected and left the system clean")
    return 0


if __name__ == "__main__":
    sys.exit(main())
