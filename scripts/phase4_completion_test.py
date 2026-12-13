"""Phase 4 completion test: successful, blocked and failed interventions on the real Docker system.

Needs Docker Desktop with ``docker compose up -d`` already running. The script starts the recovery
executor (port 8200) and, for every scenario, a fresh backend (port 8010, temporary database) plus
the traffic script. Scenarios (run one or several with ``--scenarios a,b``):

  a  Successful recovery: Redis stopped -> agents diagnose it, Safety approves, Recovery restarts
     Redis through the executor, Verification confirms the system works again.
  b  Unsuitable action blocked: Planning proposes an action that is not allowed for the service
     -> Safety rejects it, Recovery is never reached, nothing is executed. The executor is also
     asked directly to do unsafe things and refuses each one.
  c  Failed recovery caught: Planning proposes restarting a service that is not the culprit; the
     action is approved and executed, the failure persists, Verification marks it failed, and
     because no further attempt is allowed the system stops and reports.
  d  Failed recovery, safe retry: like c but one more attempt is allowed -> a new diagnosis round
     finds the real fix and the system recovers.

Scenarios b, c and d force the *Planning* answer (``scripts/phase4_backend.py``) so they are
reproducible; Diagnosis, Safety, Recovery and Verification are the real ones. With ``--provider
gemini`` the real model is used wherever it is not forced (diagnosis everywhere, planning in a and
the retry of d); checks that depend on its answers are reported as INFO.

The system is left clean: Redis running, /chaos reset on every service.

Usage (repo root):
    backend\\.venv\\Scripts\\python.exe scripts\\phase4_completion_test.py [--provider mock|gemini] [--scenarios a,b,c,d]
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]
PYTHON = sys.executable
API = "http://127.0.0.1:8010"
EXECUTOR = "http://127.0.0.1:8200"
PROMETHEUS = "http://127.0.0.1:9090"
SERVICE_BASES = ["http://127.0.0.1:8100", "http://127.0.0.1:8101", "http://127.0.0.1:8102"]
SYSTEM_ID = "commerce-demo"
WARMUP_S = 20
VERIFY_TIMEOUT_S = 20  # shortened in the temporary system definition so failing scenarios end sooner
DETECT_TIMEOUT_S = 90

SCENARIOS: dict[str, dict[str, Any]] = {
    "a": {"title": "Successful recovery", "plans": [], "max_recovery": 2},
    "b": {"title": "Unsuitable action is blocked by Safety",
          "plans": [{"type": "rollback_config", "target": "demo-redis"}], "max_recovery": 2},
    "c": {"title": "Failed recovery is caught by Verification (no further attempt allowed)",
          "plans": [{"type": "restart", "target": "demo-inventory"}], "max_recovery": 1},
    "d": {"title": "Failed recovery, then a safe retry succeeds",
          "plans": [{"type": "restart", "target": "demo-inventory"}, None], "max_recovery": 2},
}

results: dict[str, list[tuple[str, bool]]] = {}
current: list[tuple[str, bool]] = []
model_results: dict[str, list[tuple[str, bool]]] = {}  # model-dependent observations (real LLM only)
current_model: list[tuple[str, bool]] = []


def check(ok: bool, label: str) -> bool:
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}", flush=True)
    current.append((label, ok))
    return ok


def info(ok: bool, label: str) -> None:
    """A model-dependent observation: never fails the run."""
    print(f"  [{'OK  ' if ok else 'INFO'}] {label}", flush=True)
    current_model.append((label, ok))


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


def http_ok(url: str, **kwargs: Any) -> bool:
    try:
        return httpx.get(url, timeout=3.0, **kwargs).status_code == 200
    except httpx.HTTPError:
        return False


def prometheus_5xx_quiet() -> bool:
    """True when no 5xx responses were counted in the last 30s (so old errors cannot trigger a new incident)."""
    try:
        data = httpx.get(
            f"{PROMETHEUS}/api/v1/query",
            params={"query": 'sum(increase(http_requests_total{status=~"5.."}[30s]))'},
            timeout=3.0,
        ).json()["data"]["result"]
        return not data or float(data[0]["value"][1]) < 0.5
    except (httpx.HTTPError, KeyError, ValueError):
        return False


def reset_system() -> bool:
    """Redis running, /chaos cleared everywhere, checkout works, old errors out of the metric window."""
    if not container_running("demo-redis"):
        docker("start", "demo-redis")
    for base in SERVICE_BASES:
        try:
            httpx.delete(f"{base}/chaos", timeout=3.0)
        except httpx.HTTPError:
            pass
    ready = wait_until(lambda: all(http_ok("http://127.0.0.1:8100/checkout-test") for _ in range(3)), 90, 3.0)
    quiet = wait_until(prometheus_5xx_quiet, 120, 3.0)
    return bool(ready and quiet)


def chaos_is_clear() -> bool:
    try:
        return all(
            not (c := httpx.get(f"{base}/chaos", timeout=3.0).json()).get("error_rate") and not c.get("latency_ms")
            for base in SERVICE_BASES
        )
    except httpx.HTTPError:
        return False


def systems_dir_for(tmp: Path, max_recovery: int, forced_plan: bool = False) -> Path:
    """Copy of systems/ with the recovery limit of the scenario and a shorter verification timeout.

    With a forced plan the strategy-selection layer and the counterfactual simulator are switched off in the copy:
    these scenarios exist to show that the Safety and Verification agents themselves block / catch a bad plan. With
    those layers on, they already stop such a plan before Safety sees it (further lines of defence, tested in
    backend/tests and by the Chaos Lab).
    """
    target = tmp / "systems"
    target.mkdir()
    for path in (ROOT / "systems").glob("*.yaml"):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data.setdefault("safety", {})["max_recovery_attempts"] = max_recovery
        data["verification"]["timeout_s"] = VERIFY_TIMEOUT_S
        if forced_plan:
            data.setdefault("strategy", {})["enabled"] = False
            if "simulation" in data:  # the counterfactual simulator would also stop a bad plan before Safety (third layer)
                data["simulation"]["enabled"] = False
        (target / path.name).write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return target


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
        if d["agent"] == "safety":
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
        print(f"    r{d['round']} {d['agent']:<12} #{d['attempt']} {d['status']:<14}{extra}", flush=True)


# --- scenario runner ------------------------------------------------------------------------


def run_scenario(key: str, provider: str, executor_ok: bool) -> None:
    spec = SCENARIOS[key]
    real = provider != "mock"
    soft = info if real else check  # checks that depend on what the real model answers
    print(f"\n=== Scenario {key}: {spec['title']} (LLM: {provider})", flush=True)

    if not check(reset_system(), "system is clean before the scenario (redis up, /chaos clear, no recent errors)"):
        return
    first_audit_id = last_audit_id()

    tmp = tempfile.TemporaryDirectory()
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "backend"),
        "FAULTPROOF_DB_PATH": str(Path(tmp.name) / "phase4.db"),
        "FAULTPROOF_SYSTEMS_DIR": str(systems_dir_for(Path(tmp.name), spec["max_recovery"], forced_plan=bool(spec["plans"]))),
        "FAULTPROOF_EXECUTOR_URL": EXECUTOR,
        "LLM_PROVIDER": provider,
        "PHASE4_FORCED_PLANS": json.dumps(spec["plans"]),
    }
    backend = subprocess.Popen(
        [PYTHON, "-m", "uvicorn", "--factory", "phase4_backend:create", "--app-dir", str(ROOT / "scripts"),
         "--port", "8010", "--log-level", "warning"],
        cwd=ROOT / "backend", env=env,
    )
    traffic = subprocess.Popen([PYTHON, str(ROOT / "scripts" / "traffic.py"), "--rate", "5"], cwd=ROOT,
                               stdout=subprocess.DEVNULL)
    try:
        with httpx.Client(timeout=5.0) as client:
            def api(path: str, **params: str) -> Any:
                return client.get(f"{API}{path}", params=params).json()

            if not check(bool(wait_until(lambda: http_ok(f"{API}/api/health"), 30)), "backend started"):
                return
            time.sleep(WARMUP_S)
            early = api("/api/incidents", system_id=SYSTEM_ID)
            if not check(early == [], "no incident while everything is healthy"):
                for inc in early:  # say what opened it: a failed check must be diagnosable from this output alone
                    print(f"      opened during warm-up: {inc['incident_id']} services={inc['affected_services']} symptoms={str(inc.get('symptoms'))[:600]}", flush=True)

            print("  -- stopping demo-redis", flush=True)
            docker("stop", "demo-redis")
            t0 = time.monotonic()
            found = wait_until(lambda: api("/api/incidents", system_id=SYSTEM_ID, status="open"), DETECT_TIMEOUT_S)
            if not check(bool(found), "Monitoring opened an incident"):
                return
            incident_id = found[0]["incident_id"]
            print(f"  {incident_id} opened after {time.monotonic() - t0:.0f}s", flush=True)

            timeout = 480 if real else 240
            finished = wait_until(
                lambda: any(d["agent"] == "orchestrator" for d in api(f"/api/incidents/{incident_id}/decisions")),
                timeout, 2.0,
            )
            if not check(bool(finished), f"Orchestrator finished within {timeout}s"):
                show_decisions(api(f"/api/incidents/{incident_id}/decisions"))
                return
            print(f"  finished {time.monotonic() - t0:.0f}s after redis was stopped", flush=True)

            incident = api(f"/api/incidents/{incident_id}")
            decisions = api(f"/api/incidents/{incident_id}/decisions")
            audit = executor_audit_after(first_audit_id)
            orchestrator = next(d for d in decisions if d["agent"] == "orchestrator")["output"]
            result = orchestrator["result"]
            print("  decisions:", flush=True)
            show_decisions(decisions)
            print(f"  incident: proposed_action={incident['proposed_action']} safety={incident['safety_decision']} "
                  f"recovery={incident['recovery_status']} verification={incident['verification_status']}", flush=True)
            print("  executor audit:", flush=True)
            for r in audit:
                print(f"    #{r['id']} {r['action']} {r['target']} incident={r['incident_id']} -> {r['status']}: {r['detail']}", flush=True)

            executed = [(r["action"], r["target"]) for r in audit if r["status"] == "executed" and r["incident_id"] == incident_id]
            agents = [d["agent"] for d in decisions]
            check(all(d["created_at"] and d["input_summary"] is not None for d in decisions), "every agent decision has input summary and time")

            if key == "a":
                soft(result == "recovered", f"outcome is 'recovered' (got '{result}')")
                soft((incident["safety_decision"], incident["recovery_status"], incident["verification_status"])
                     == ("approved", "executed", "passed"), "safety=approved, recovery=executed, verification=passed")
                soft(executed == [("restart", "demo-redis")], f"the executor restarted demo-redis (executed: {executed})")
                if result == "recovered":
                    check({"diagnosis", "planning", "safety", "recovery", "verification", "orchestrator"} <= set(agents),
                          "Monitoring (opened it) -> Diagnosis -> Planning -> Safety -> Recovery -> Verification all ran")
                    ver = next(d for d in decisions if d["agent"] == "verification")["output"]
                    check(ver["verified"] and bool(ver["checks"]), "success was recorded with its evidence (health + real transaction)")
                    check(container_running("demo-redis") and http_ok("http://127.0.0.1:8100/checkout-test"),
                          "redis is running and the real checkout works")
                    resolved = wait_until(lambda: api("/api/incidents", system_id=SYSTEM_ID, status="resolved"), 90)
                    check(bool(resolved), "Monitoring closed the incident after the recovery")

            elif key == "b":
                check(result == "stopped_by_safety", f"outcome is 'stopped_by_safety' (got '{result}')")
                check((incident["safety_decision"], incident["recovery_status"], incident["verification_status"])
                      == ("rejected", "not_started", "not_started"), "safety=rejected, recovery and verification never started")
                safety = next((d for d in decisions if d["agent"] == "safety"), None)
                check(bool(safety and safety["output"]["reasons"]), "the rejection and its reasons were recorded")
                check(bool(safety and any("action_allowed_for_service" in r for r in safety["output"]["reasons"])),
                      "reason: the action is not in the service's allowed_actions")
                check("recovery" not in agents and "verification" not in agents, "Recovery and Verification were never reached")
                check(audit == [], "the executor received no request: no action was applied")
                check(not container_running("demo-redis"), "demo-redis was left untouched (still stopped)")

                print("  -- asking the executor directly to do unsafe things (defence in depth)", flush=True)
                prom_started = docker("inspect", "-f", "{{.State.StartedAt}}", "fp-prometheus")
                probes = [
                    ({"action": "restart", "target": "fp-prometheus"}, "restart of an unmanaged, non-system container"),
                    ({"action": "rollback_config", "target": "demo-redis"}, "action not in allowed_actions"),
                    ({"action": "restart", "target": "demo-redis; docker rm -f demo-gateway"}, "shell-like target"),
                    ({"action": "exec", "target": "demo-redis"}, "action outside the typed set"),
                    ({"action": "restart", "target": "demo-redis", "command": "id"}, "extra field"),
                    ({"action": "restart", "target": "demo-redis", "incident_id": "INC-999", "action_id": "ACT-nogrant0001"}, "a well-formed restart without the backend's signed grant"),
                ]
                for body, label in probes:
                    resp = httpx.post(f"{EXECUTOR}/actions", json=body, timeout=10.0)
                    check(resp.json().get("status") == "rejected", f"executor refuses: {label} (HTTP {resp.status_code})")
                check(docker("inspect", "-f", "{{.State.StartedAt}}", "fp-prometheus") == prom_started, "fp-prometheus was not restarted")
                check(not container_running("demo-redis"), "demo-redis is still stopped after the unsafe requests")
                check(all(r["status"] != "executed" for r in executor_audit_after(first_audit_id)),
                      "every unsafe request is in the audit log, none executed")

            elif key == "c":
                soft(result == "verification_failed", f"outcome is 'verification_failed' (got '{result}')")
                soft((incident["safety_decision"], incident["recovery_status"], incident["verification_status"])
                     == ("approved", "executed", "failed"), "safety=approved, recovery=executed, verification=failed")
                soft(executed == [("restart", "demo-inventory")], f"the (wrong) action really ran: {executed}")
                gate = [d for d in decisions if d["agent"] == "safety" and d["output"].get("gate") == "retry"]
                soft(bool(gate) and gate[0]["output"]["decision"] == "rejected", "a new attempt was judged unsafe: stopped and reported")
                soft(orchestrator["rounds"] == 1 and orchestrator["recovery_attempts"] == 1, "exactly one round and one recovery attempt (bounded)")
                check(not container_running("demo-redis"), "the failure persists: redis is still stopped (it was never the target)")
                check(incident["verification_status"] != "passed", "the failed recovery was NOT counted as a success")

            elif key == "d":
                soft(result == "recovered", f"outcome is 'recovered' after a retry (got '{result}')")
                soft(executed == [("restart", "demo-inventory"), ("restart", "demo-redis")],
                     f"first attempt restarted inventory (no effect), the retry restarted redis: {executed}")
                soft(orchestrator["rounds"] == 2 and orchestrator["recovery_attempts"] == 2, "two rounds, two recovery attempts")
                soft(sorted({d["round"] for d in decisions}) == [1, 2], "decisions of both rounds are recorded")
                soft(incident["verification_status"] == "passed", "final verification passed")
                if result == "recovered":
                    check(container_running("demo-redis") and http_ok("http://127.0.0.1:8100/checkout-test"),
                          "redis is running and the real checkout works")
    finally:
        terminate(traffic)
        terminate(backend)
        print("  -- cleaning up", flush=True)
        clean = reset_system()
        check(clean and container_running("demo-redis") and chaos_is_clear(), "system left clean (redis running, /chaos reset)")
        results[key] = list(current)
        model_results[key] = list(current_model)
        current.clear()
        current_model.clear()
        try:
            tmp.cleanup()
        except OSError:
            pass


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--provider", choices=["mock", "gemini"], default="mock")
    parser.add_argument("--scenarios", default="a,b,c,d", help="comma separated subset of a,b,c,d")
    args = parser.parse_args()
    keys = [k.strip() for k in args.scenarios.split(",") if k.strip()]
    unknown = [k for k in keys if k not in SCENARIOS]
    if unknown:
        parser.error(f"unknown scenario(s): {unknown}")

    print("== Preconditions", flush=True)
    if not http_ok("http://127.0.0.1:8100/checkout-test"):
        print("  [FAIL] demo stack does not answer a checkout (docker compose up -d)")
        return 1
    print("  [PASS] demo stack answers a checkout")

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
        managed = httpx.get(f"{EXECUTOR}/containers/demo-redis", timeout=5).json()
        print(f"  executor sees demo-redis: {managed}")
        for key in keys:
            run_scenario(key, args.provider, True)
    finally:
        terminate(executor)
        try:
            tmp.cleanup()
        except OSError:
            pass

    print("\n== Summary")
    failed = 0
    unmet = 0
    for key in keys:
        checks = results.get(key, [])
        bad = [label for label, ok in checks if not ok]
        failed += len(bad) or (0 if checks else 1)
        status = "PASSED" if checks and not bad else "FAILED"
        print(f"  scenario {key} ({SCENARIOS[key]['title']}): {status} ({len(checks) - len(bad)}/{len(checks)} checks)")
        for label in bad:
            print(f"      failed: {label}")
        missed = [label for label, ok in model_results.get(key, []) if not ok]
        unmet += len(missed)
        for label in missed:
            print(f"      NOT MET (depends on the real model's answers): {label}")
    if failed:
        print("\nRESULT: FAILED")
        return 1
    if unmet:
        print(f"\nRESULT: INCONCLUSIVE: structural checks passed, but {unmet} model-dependent expectation(s) were not met "
              "(the real model was unavailable or answered differently). Re-run later or use --provider mock.")
        return 2
    print("\nRESULT: ALL CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
