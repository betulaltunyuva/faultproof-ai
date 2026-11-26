"""Phase 2 completion test: stop a service and check the system detects it automatically.

Needs Docker Desktop with ``docker compose up -d`` already running. The script starts its own
backend (temporary database, port 8010) and the traffic script, stops ``demo-redis``, waits for
the Monitoring Agent to open an incident, checks its contents, then restarts Redis and waits
for the incident to resolve.

Usage (repo root):
    backend\\.venv\\Scripts\\python.exe scripts\\phase2_completion_test.py
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
API = "http://127.0.0.1:8010"
SYSTEM_ID = "commerce-demo"
BASELINE_S = 25      # watch a healthy system first: no incident may appear
DETECT_TIMEOUT_S = 90
RESOLVE_TIMEOUT_S = 120

failures: list[str] = []


def check(ok: bool, label: str) -> bool:
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}", flush=True)
    if not ok:
        failures.append(label)
    return ok


def docker(*args: str) -> None:
    subprocess.run(["docker", *args], check=True, capture_output=True, text=True)


def incidents(client: httpx.Client, **params: str) -> list[dict]:
    return client.get(f"{API}/api/incidents", params={"system_id": SYSTEM_ID, **params}).json()


def wait_until(predicate, timeout_s: float, step_s: float = 2.0):  # type: ignore[no-untyped-def]
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(step_s)
    return None


def terminate(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def _api_up(client: httpx.Client) -> bool | None:
    try:
        return True if client.get(f"{API}/api/health").status_code == 200 else None
    except httpx.HTTPError:
        return None


def main() -> int:
    print("== Preconditions")
    with httpx.Client(timeout=3.0) as client:
        try:
            ok = client.get("http://127.0.0.1:8100/checkout-test").status_code == 200
        except httpx.HTTPError:
            ok = False
        if not check(ok, "demo stack answers a checkout (docker compose up -d)"):
            return 1

    tmp = tempfile.TemporaryDirectory()
    env = {**os.environ, "FAULTPROOF_DB_PATH": str(Path(tmp.name) / "completion.db")}
    backend = subprocess.Popen(
        [PYTHON, "-m", "uvicorn", "app.main:app", "--port", "8010", "--log-level", "warning"],
        cwd=ROOT / "backend", env=env,
    )
    traffic = subprocess.Popen([PYTHON, str(ROOT / "scripts" / "traffic.py"), "--rate", "5"], cwd=ROOT)
    redis_stopped = False
    try:
        with httpx.Client(timeout=5.0) as client:
            if not check(wait_until(lambda: _api_up(client), 30) is not None, "backend started"):
                return 1

            print(f"== Baseline: healthy system for {BASELINE_S}s must produce no incident")
            time.sleep(BASELINE_S)
            check(incidents(client) == [], "no incident while everything is healthy")

            print("== Stopping demo-redis")
            docker("stop", "demo-redis")
            redis_stopped = True
            t0 = time.monotonic()

            found = wait_until(lambda: incidents(client, status="open"), DETECT_TIMEOUT_S)
            if not check(found is not None, f"incident opened automatically within {DETECT_TIMEOUT_S}s"):
                return 1
            incident = found[0]
            print(f"  detected after {time.monotonic() - t0:.0f}s: {incident['incident_id']}")
            print(f"  affected_services: {incident['affected_services']}")
            for s in incident["symptoms"]:
                print(f"  symptom: {s}")

            check(incident["system_id"] == SYSTEM_ID, "system_id is correct")
            check("inventory" in incident["affected_services"], "inventory is in affected_services")
            check(any("dependency 'redis' unreachable" in s for s in incident["symptoms"]),
                  "symptoms mention the unreachable redis dependency")
            check(any("5xx error rate" in s for s in incident["symptoms"]), "symptoms contain a 5xx error rate")
            check(incident["root_cause_candidates"] == [] and incident["proposed_action"] is None
                  and incident["safety_decision"] == "pending" and incident["recovery_status"] == "not_started"
                  and incident["verification_status"] == "not_started",
                  "fields owned by later phases stay at defaults")

            time.sleep(15)
            check(len(incidents(client)) == 1, "ongoing failure updated the same incident (no duplicates)")

            print("== Starting demo-redis again")
            docker("start", "demo-redis")
            redis_stopped = False
            resolved = wait_until(lambda: incidents(client, status="resolved"), RESOLVE_TIMEOUT_S)
            check(resolved is not None, f"incident resolved after recovery within {RESOLVE_TIMEOUT_S}s")
    finally:
        if redis_stopped:
            docker("start", "demo-redis")
        terminate(traffic)
        terminate(backend)
        try:
            tmp.cleanup()
        except OSError:
            pass  # Windows may still hold the sqlite file for a moment

    print("\nRESULT:", "FAILED" if failures else "ALL CHECKS PASSED")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
