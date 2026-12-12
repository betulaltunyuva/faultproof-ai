"""Notification system completion test: the same agents, unchanged, on a second and different system.

Needs Docker Desktop with the notification stack running (``docker compose up -d``). For every scenario
the script starts a fresh backend (port 8011, temporary database, ONLY ``systems/notification.yaml``) and
the recovery executor (port 8200), sends continuous traffic, breaks the system and checks that every agent
does its part, with no commerce-specific code anywhere:

  a  Worker stopped:      Monitoring opens an incident, Diagnosis names the worker, Safety approves,
                          Recovery restarts ``notify-worker``, Verification (a real notification that the
                          worker must process) passes.
  b  Queue stopped:       same flow; the root cause is the Redis queue, Recovery restarts ``notify-queue``.
  c  Worker faults:       error injection on the worker; Recovery resets the test configuration
                          (``rollback_config``) and Verification passes.

In every scenario the candidate plans are first tried on a throw-away copy of the system (Counterfactual Simulator,
``compose.sim.notification.yaml``); the plan applied for real must have recovered that copy.

At the end it runs the zero-code check (no system names in the agent code, no undeclared change) and leaves the system
clean (all containers running, /chaos reset).

Usage (repo root):
    backend\\.venv\\Scripts\\python.exe scripts\\notification_completion_test.py [--provider mock] [--scenarios a,b,c]
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

import httpx

ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
API = "http://127.0.0.1:8011"          # the FaultProof backend started by this script
EXECUTOR = "http://127.0.0.1:8200"
PROMETHEUS = "http://127.0.0.1:9090"
NOTIFY_API = "http://127.0.0.1:8300"
NOTIFY_WORKER = "http://127.0.0.1:8301"
SYSTEM_ID = "notification-demo"
CONTAINERS = ["notify-queue", "notify-worker", "notify-api"]
WARMUP_S = 20
DETECT_TIMEOUT_S = 90

SCENARIOS: dict[str, dict[str, Any]] = {
    "a": {
        "title": "Worker stopped",
        "root_cause": "worker",
        "action": ("restart", "notify-worker"),
        "break": lambda: docker("stop", "notify-worker"),
    },
    "b": {
        "title": "Queue (Redis) stopped",
        "root_cause": "queue",
        # A datastore exports no HTTP metrics, so Monitoring flags the services that suffer from it.
        "affected": ["api", "worker"],
        "action": ("restart", "notify-queue"),
        "break": lambda: docker("stop", "notify-queue"),
    },
    "c": {
        "title": "Worker error injection (all jobs fail)",
        "root_cause": "worker",
        "action": ("rollback_config", "notify-worker"),
        "break": lambda: httpx.post(f"{NOTIFY_WORKER}/chaos", json={"error_rate": 1.0}, timeout=5.0).raise_for_status(),
    },
}

results: dict[str, list[tuple[str, bool]]] = {}
current: list[tuple[str, bool]] = []


def check(ok: bool, label: str) -> bool:
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}", flush=True)
    current.append((label, ok))
    return ok


# --- helpers --------------------------------------------------------------------------------


def docker(*args: str, check_rc: bool = True) -> str:
    proc = subprocess.run(["docker", *args], capture_output=True, text=True)
    if check_rc and proc.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def container_running(name: str) -> bool:
    return docker("inspect", "-f", "{{.State.Running}}", name, check_rc=False) == "true"


def wait_until(predicate: Callable[[], Any], timeout_s: float, step_s: float = 2.0) -> Any:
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


def http_ok(url: str) -> bool:
    try:
        return httpx.get(url, timeout=3.0).status_code == 200
    except httpx.HTTPError:
        return False


def prometheus_5xx_quiet() -> bool:
    """True when no 5xx were counted for the notification system in the last 30s."""
    try:
        data = httpx.get(
            f"{PROMETHEUS}/api/v1/query",
            params={"query": f'sum(increase(http_requests_total{{status=~"5..",system="{SYSTEM_ID}"}}[30s]))'},
            timeout=3.0,
        ).json()["data"]["result"]
        return not data or float(data[0]["value"][1]) < 0.5
    except (httpx.HTTPError, KeyError, ValueError):
        return False


def chaos_is_clear() -> bool:
    try:
        return all(
            not (c := httpx.get(f"{base}/chaos", timeout=3.0).json()).get("error_rate") and not c.get("latency_ms")
            for base in (NOTIFY_API, NOTIFY_WORKER)
        )
    except httpx.HTTPError:
        return False


def system_clean() -> bool:
    return all(container_running(c) for c in CONTAINERS) and chaos_is_clear()


def reset_system() -> bool:
    """All containers running with empty in-memory logs, /chaos clear, notifications flow, old errors out of the window."""
    for name in CONTAINERS:
        if not container_running(name):
            docker("start", name)
    # The components keep their recent logs in memory; restarting them gives each scenario a clean log
    # buffer, so the diagnosis is not influenced by the previous scenario's errors.
    docker("restart", "notify-api", "notify-worker")
    ready = wait_until(lambda: all(http_ok(f"{NOTIFY_API}/notify-test") for _ in range(3)) and chaos_is_clear(), 90, 3.0)
    quiet = wait_until(prometheus_5xx_quiet, 120, 3.0)
    return bool(ready and quiet)


class Traffic(threading.Thread):
    """Steady stream of notifications (about 5 per second) so error rates can be measured."""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self._stop_event = threading.Event()

    def run(self) -> None:
        with httpx.Client(timeout=3.0) as client:
            while not self._stop_event.is_set():
                try:
                    client.post(f"{NOTIFY_API}/notifications", json={"channel": "email", "message": "load"})
                except httpx.HTTPError:
                    pass
                self._stop_event.wait(0.2)

    def stop(self) -> None:
        self._stop_event.set()
        self.join(timeout=5)


def executor_audit_after(first_id: int) -> list[dict]:
    rows = httpx.get(f"{EXECUTOR}/requests", params={"limit": 500}, timeout=5.0).json()
    return sorted((r for r in rows if r["id"] > first_id), key=lambda r: r["id"])


def last_audit_id() -> int:
    rows = httpx.get(f"{EXECUTOR}/requests", params={"limit": 1}, timeout=5.0).json()
    return rows[0]["id"] if rows else 0


def show_decisions(decisions: list[dict]) -> None:
    for d in decisions:
        out = d["output"]
        extra = ""
        if d["agent"] == "diagnosis" and d["status"] == "ok":
            cands = [f"{c['service']}({len(c['evidence_ids'])} ev)" for c in out.get("candidates", [])]
            extra = f" -> {cands}"
        elif d["agent"] == "safety":
            extra = f" -> {out.get('decision')}" + (f" {out['reasons']}" if out.get("reasons") else "")
        elif d["agent"] == "recovery":
            extra = f" -> executor {out.get('status')}: {out.get('detail')}"
        elif d["agent"] == "verification":
            extra = f" -> verified={out.get('verified')}: {out.get('summary')}"
        elif d["agent"] == "orchestrator":
            extra = f" -> {out.get('result')} (rounds={out.get('rounds')}, recovery attempts={out.get('recovery_attempts')})"
        elif d["agent"] == "planning" and d["status"] == "ok":
            extra = f" -> {out.get('proposed_action')}"
        elif d["status"] != "ok":
            extra = f" -> {str(out)[:150]}"
        print(f"    r{d['round']} {d['agent']:<12} #{d['attempt']} {d['status']:<10}{extra}", flush=True)


# --- scenario runner ------------------------------------------------------------------------


def run_scenario(key: str, provider: str) -> None:
    spec = SCENARIOS[key]
    root_cause = spec["root_cause"]
    print(f"\n=== Scenario {key}: {spec['title']} (LLM: {provider})", flush=True)
    if not check(reset_system(), "system is clean before the scenario (containers up, /chaos clear, no recent errors)"):
        return
    first_audit_id = last_audit_id()

    tmp = tempfile.TemporaryDirectory()
    systems = Path(tmp.name) / "systems"
    systems.mkdir()
    # Only the notification system: the commerce demo may or may not be running and must not matter here.
    (systems / "notification.yaml").write_text((ROOT / "systems" / "notification.yaml").read_text(encoding="utf-8"), encoding="utf-8")
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "backend"),
        "FAULTPROOF_DB_PATH": str(Path(tmp.name) / "notification.db"),
        "FAULTPROOF_SYSTEMS_DIR": str(systems),
        "FAULTPROOF_EXECUTOR_URL": EXECUTOR,
        "LLM_PROVIDER": provider,  # given on the command line; the .env file is never touched
    }
    backend = subprocess.Popen(
        [PYTHON, "-m", "uvicorn", "app.main:app", "--port", "8011", "--log-level", "warning"],
        cwd=ROOT / "backend", env=env,
    )
    traffic = Traffic()
    traffic.start()
    try:
        with httpx.Client(timeout=5.0) as client:
            def api(path: str, **params: str) -> Any:
                return client.get(f"{API}{path}", params=params).json()

            if not check(bool(wait_until(lambda: http_ok(f"{API}/api/health"), 30)), "backend started"):
                return
            time.sleep(WARMUP_S)
            check(api("/api/incidents", system_id=SYSTEM_ID) == [], "no incident while everything is healthy")

            print(f"  -- breaking the system: {spec['title']}", flush=True)
            spec["break"]()
            t0 = time.monotonic()
            found = wait_until(lambda: api("/api/incidents", system_id=SYSTEM_ID, status="open"), DETECT_TIMEOUT_S)
            if not check(bool(found), "Monitoring opened an incident"):
                return
            incident_id = found[0]["incident_id"]
            print(f"  {incident_id} opened after {time.monotonic() - t0:.0f}s; symptoms: {found[0]['symptoms']}", flush=True)

            finished = wait_until(
                lambda: any(d["agent"] == "orchestrator" for d in api(f"/api/incidents/{incident_id}/decisions")), 600, 2.0
            )  # a real LLM may need up to 120 s per request, with retries (mock finishes in seconds)
            if not check(bool(finished), "Orchestrator finished within 600s"):
                show_decisions(api(f"/api/incidents/{incident_id}/decisions"))
                return
            print(f"  finished {time.monotonic() - t0:.0f}s after the fault", flush=True)

            incident = api(f"/api/incidents/{incident_id}")
            decisions = api(f"/api/incidents/{incident_id}/decisions")
            audit = executor_audit_after(first_audit_id)
            orchestrator = next(d for d in decisions if d["agent"] == "orchestrator")["output"]
            print("  decisions:", flush=True)
            show_decisions(decisions)
            print(f"  incident: affected={incident['affected_services']} proposed_action={incident['proposed_action']} "
                  f"safety={incident['safety_decision']} recovery={incident['recovery_status']} "
                  f"verification={incident['verification_status']}", flush=True)
            print("  executor audit:", flush=True)
            for r in audit:
                print(f"    #{r['id']} {r['action']} {r['target']} incident={r['incident_id']} -> {r['status']}: {r['detail']}", flush=True)

            agents = {d["agent"] for d in decisions}
            candidates = incident["root_cause_candidates"]
            executed = [(r["action"], r["target"]) for r in audit if r["status"] == "executed" and r["incident_id"] == incident_id]

            expected_affected = spec.get("affected", [root_cause])
            check(all(s in incident["affected_services"] for s in expected_affected),
                  f"Monitoring flagged {expected_affected} as affected: {incident['affected_services']}")
            check(bool(candidates) and candidates[0]["service"] == root_cause and bool(candidates[0]["evidence_ids"]),
                  f"Diagnosis ranked '{root_cause}' first, with evidence ({candidates[0]['evidence_ids'] if candidates else '-'})")
            check(tuple(incident["proposed_action"].values()) == spec["action"] if incident["proposed_action"] else False,
                  f"Planning proposed {spec['action']}")
            check(incident["safety_decision"] == "approved", "Safety approved the action")
            check(incident["recovery_status"] == "executed" and executed == [spec["action"]],
                  f"Recovery executed exactly {spec['action']} through the executor (executed: {executed})")
            check(incident["verification_status"] == "passed", "Verification passed")
            check(orchestrator["result"] == "recovered", f"outcome is 'recovered' (got '{orchestrator['result']}')")
            check({"diagnosis", "planning", "safety", "recovery", "verification", "orchestrator"} <= agents,
                  "Monitoring (opened it) -> Diagnosis -> Planning -> Safety -> Recovery -> Verification all ran")
            ver = next((d for d in decisions if d["agent"] == "verification"), None)
            check(bool(ver and ver["output"]["verified"] and ver["output"]["checks"]),
                  "success was recorded with its evidence (health + a real notification processed by the worker)")
            check(all(d["created_at"] and d["input_summary"] is not None for d in decisions),
                  "every agent decision has an input summary and a time")
            sims = api(f"/api/incidents/{incident_id}/simulations")
            for sim in sims:
                print(f"  simulation: {sim['status']}, decision {sim['decision']}, selected {sim['selected_plan_id']}", flush=True)
                for plan in sim["plans"]:
                    print(f"    {plan['plan_id']} {plan['label']}: {plan['status']} in {plan['duration_s']} s ({plan['summary'][:140]})", flush=True)
            chosen = [pl for sim in sims for pl in sim["plans"] if pl["plan_id"] == sim["selected_plan_id"]]
            check(bool(sims) and sims[0]["decision"] == "apply_selected" and bool(chosen) and chosen[0]["status"] == "RECOVERED"
                  and all(pl["cleaned_up"] is not False for sim in sims for pl in sim["plans"]),
                  "the Counterfactual Simulator recovered a throw-away copy first (compose.sim.notification.yaml) and removed it again")
            check(all(container_running(c) for c in CONTAINERS) and http_ok(f"{NOTIFY_API}/notify-test"),
                  "all containers run and a real notification is processed end to end")
            resolved = wait_until(lambda: api("/api/incidents", system_id=SYSTEM_ID, status="resolved"), 90)
            check(bool(resolved), "Monitoring closed the incident after the recovery")
    finally:
        traffic.stop()
        terminate(backend)
        print("  -- cleaning up", flush=True)
        clean = reset_system()
        check(clean and system_clean(), "system left clean (containers running, /chaos reset)")
        results[key] = list(current)
        current.clear()
        try:
            tmp.cleanup()
        except OSError:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--provider", choices=["mock", "gemini"], default="mock")
    parser.add_argument("--scenarios", default="a,b,c", help="comma separated subset of a,b,c")
    args = parser.parse_args()
    keys = [k.strip() for k in args.scenarios.split(",") if k.strip()]
    unknown = [k for k in keys if k not in SCENARIOS]
    if unknown:
        parser.error(f"unknown scenario(s): {unknown}")

    print("== Preconditions", flush=True)
    if not http_ok(f"{NOTIFY_API}/notify-test"):
        print("  [FAIL] notification stack does not answer (docker compose up -d --build)")
        return 1
    print("  [PASS] notification stack processes a test notification end to end")

    tmp = tempfile.TemporaryDirectory()
    executor = subprocess.Popen(
        [PYTHON, "-m", "uvicorn", "executor.main:app", "--host", "127.0.0.1", "--port", "8200", "--log-level", "warning"],
        cwd=ROOT / "recovery-executor",
        env={**os.environ, "EXECUTOR_AUDIT_DB": str(Path(tmp.name) / "executor_audit.db")},
    )
    try:
        if not wait_until(lambda: http_ok(f"{EXECUTOR}/health"), 30):
            print("  [FAIL] recovery executor did not start (pip install -r recovery-executor/requirements.txt)")
            return 1
        print("  [PASS] recovery executor started")
        for key in keys:
            run_scenario(key, args.provider)
    finally:
        terminate(executor)
        try:
            tmp.cleanup()
        except OSError:
            pass

    print("\n== Agent code untouched", flush=True)
    # The maintained proof (scripts/zero_code_check.py): the agent code names no system, and every change since the baseline is a declared,
    # general-purpose one. (A plain `git diff HEAD -- backend/app/agents` failed for ANY uncommitted change, even a general-purpose one.)
    check = subprocess.run([PYTHON, str(ROOT / "scripts" / "zero_code_check.py"), "verify"], cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
    summary = [line for line in check.stdout.splitlines() if line.startswith(("core files", "declared", "  CHANGED", "  HIT", "  UNDECLARED"))]
    print("  " + "\n  ".join(summary or [check.stdout.strip()[-400:]]))
    results["agents"] = [("zero-code check: no system names in the agent code, no undeclared change", check.returncode == 0)]

    print("\n== Summary")
    failed = 0
    for key in [*keys, "agents"]:
        checks = results.get(key, [])
        bad = [label for label, ok in checks if not ok]
        failed += len(bad) or (0 if checks else 1)
        name = SCENARIOS[key]["title"] if key in SCENARIOS else "agent code untouched"
        print(f"  {key} ({name}): {'PASSED' if checks and not bad else 'FAILED'} ({len(checks) - len(bad)}/{len(checks)} checks)")
        for label in bad:
            print(f"      failed: {label}")
    print("\nRESULT: " + ("FAILED" if failed else "ALL CHECKS PASSED"))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
