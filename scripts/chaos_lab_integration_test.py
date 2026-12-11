"""REAL integration test: Chaos Lab + hypothesis testing + risk gate + traces + memory + AI status, on the Docker system.

Needs Docker Desktop with ``docker compose up -d`` (add ``-f compose.chaos.yaml`` for the network scenarios). It really stops
Redis and injects /chaos faults into the demo containers, through the dashboard's own API, and always cleans up. It uses the
MOCK LLM by default (no quota used); ``--provider gemini`` uses the real model and its quota.

  backend\\.venv\\Scripts\\python.exe scripts\\chaos_lab_integration_test.py
  backend\\.venv\\Scripts\\python.exe scripts\\chaos_lab_integration_test.py --scenarios redis_down,double_fault_redis_and_order --keep-running

Exit code 0 only if every checked scenario ended in an expected outcome with the system clean afterwards.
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

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.experiments import stack  # noqa: E402

PYTHON = sys.executable
EXPECTED = {
    "redis_down": {"recovered"},
    "inventory_error_injection": {"recovered"},
    "inventory_latency_injection": {"recovered"},
    "subtle_latency_inventory": {"recovered"},  # below every threshold: needs the learned anomaly detection (monitoring.anomaly.detect)
    "order_error_injection": {"recovered", "recovery_failed"},  # a mid-chain fault: the honest outcome is reported either way
    "double_fault_redis_and_order": {"recovered", "partially_recovered", "needs_attention"},
    "multi_two_service_crashes": {"recovered", "partially_recovered", "needs_attention"},
    "multi_staggered_redis_then_order": {"recovered", "partially_recovered", "needs_attention"},
    "multi_cascade_single_root": {"recovered"},
    "multi_duplicate_alarm_order": {"recovered", "partially_recovered", "needs_attention"},
    "multi_inventory_latency_order_errors": {"recovered", "partially_recovered", "needs_attention"},
    "multi_partial_redis_and_network": {"partially_recovered", "needs_attention", "recovery_failed"},  # the toxic cannot be removed by any agent action
    "multi_success_and_failed_action": {"partially_recovered", "needs_attention", "recovery_failed"},
    "network_latency_inventory": {"recovery_failed", "recovered"},
    "bad_deploy_order": {"recovered"},
    "pool_exhaustion_inventory": {"recovered"},
    "memory_leak_order": {"recovered"},
    "bad_deploy_with_redis_down": {"recovered"},  # one rollback + one restart: both are automatic and verified
}
ROWS: list[dict] = []  # one per run, printed as a table at the end


def log(message: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--scenarios", default="redis_down,inventory_error_injection")
    parser.add_argument("--provider", choices=["mock", "gemini"], default="mock")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--keep-running", action="store_true", help="leave the backend (and traffic) running afterwards for a manual look")
    parser.add_argument("--timeout-s", type=float, default=420)
    args = parser.parse_args()
    api = f"http://127.0.0.1:{args.port}"
    executor = "http://127.0.0.1:8200"
    failures: list[str] = []

    if not stack.reset_system():
        log("the demo stack is not clean/up: run `docker compose up -d` first")
        return 1
    tmp = tempfile.TemporaryDirectory()
    keep_dir = tempfile.mkdtemp(prefix="fp-lab-") if args.keep_running else None  # databases of a run left for a manual look
    workdir = keep_dir or tmp.name
    procs: list[subprocess.Popen] = []
    try:
        procs.append(subprocess.Popen(
            [PYTHON, "-m", "uvicorn", "executor.main:app", "--host", "127.0.0.1", "--port", "8200", "--log-level", "warning"],
            cwd=ROOT / "recovery-executor", env={**os.environ, "EXECUTOR_AUDIT_DB": str(Path(workdir) / "audit.db")},
        ))
        env = {
            **os.environ, "PYTHONPATH": str(ROOT / "backend"), "FAULTPROOF_DB_PATH": str(Path(workdir) / "lab.db"),
            "FAULTPROOF_EXECUTOR_URL": executor, "LLM_PROVIDER": args.provider, "FAULTPROOF_CHAOS_LAB": "1",
            "FAULTPROOF_MEMORY_DB": str(Path(workdir) / "memory.db"),
        }
        if stack.http_ok("http://127.0.0.1:8474/version"):  # the Toxiproxy of compose.chaos.yaml is up: network scenarios become available
            env["FAULTPROOF_TOXIPROXY_URL"] = "http://127.0.0.1:8474"
        procs.append(subprocess.Popen(
            [PYTHON, "-m", "uvicorn", "app.main:app", "--port", str(args.port), "--log-level", "warning"], cwd=ROOT / "backend", env=env,
        ))
        procs.append(subprocess.Popen([PYTHON, str(ROOT / "scripts" / "traffic.py"), "--rate", "5", "--workers", "4"], cwd=ROOT, stdout=subprocess.DEVNULL))
        if not stack.wait_until(lambda: stack.http_ok(f"{api}/api/health") and stack.http_ok(f"{executor}/health"), 60):
            log("backend or executor did not start")
            return 1
        log("warming up (25 s) ...")
        time.sleep(25)

        with httpx.Client(timeout=10.0) as client:
            status = client.get(f"{api}/api/llm/status").json()
            log(f"AI status: {status['state']} ({status['message']})")
            if args.provider == "mock" and status["state"] != "mock":
                failures.append("the mock LLM was not reported as mock")
            scenarios = {s["id"]: s for s in client.get(f"{api}/api/chaos/scenarios").json()}
            for sid in [s.strip() for s in args.scenarios.split(",")]:
                info = scenarios.get(sid)
                if info is None or not info["available"]:
                    log(f"SKIP {sid}: {info['unavailable_reason'] if info else 'unknown scenario'}")
                    continue
                log(f"=== {sid} ===")
                start = client.post(f"{api}/api/chaos/experiments", json={"scenario_id": sid})
                if start.status_code != 202:
                    failures.append(f"{sid}: start refused {start.status_code} {start.text[:120]}")
                    continue
                eid = start.json()["experiment_id"]
                if client.post(f"{api}/api/chaos/experiments", json={"scenario_id": sid}).status_code != 409:
                    failures.append(f"{sid}: a second experiment was not refused while one runs")
                deadline = time.time() + args.timeout_s
                seen_stages: list[str] = []
                detail = {}
                while time.time() < deadline:
                    detail = client.get(f"{api}/api/chaos/experiments/{eid}").json()
                    running = [s["stage"] for s in detail["stages"] if s["state"] == "running"]
                    if running and (not seen_stages or seen_stages[-1] != running[0]):
                        seen_stages.append(running[0])
                        log(f"  stage in progress: {running[0]}")
                    if detail["status"] != "running":
                        break
                    time.sleep(3)
                else:
                    client.post(f"{api}/api/chaos/experiments/{eid}/stop")
                    failures.append(f"{sid}: did not finish within {args.timeout_s:.0f}s (stop requested)")
                    time.sleep(20)
                    continue
                report = detail["report"]
                log(f"  status={detail['status']} outcome={report['outcome']} detected={report['detected']} mttd={report['mttd_s']}s "
                    f"candidates={report['rca_candidates']} hits={report['rca_hits']} healthy_end={report['system_healthy_at_end']} cleanup_ok={report['cleanup_ok']}")
                actions = []
                if report["incident_id"]:
                    for d in client.get(f"{api}/api/incidents/{report['incident_id']}/decisions").json():
                        if d["agent"] == "recovery":
                            actions.append(json.dumps(d["output"].get("results") or d["output"].get("executed") or d["output"], default=str)[:160])
                ROWS.append({"scenario": sid, "outcome": report["outcome"], "mttd_s": report["mttd_s"], "duration_s": round(time.time() - (deadline - args.timeout_s), 1),
                             "hits": report["rca_hits"], "candidates": report["rca_candidates"], "actions": actions, "clean": bool(report["cleanup_ok"] and report["system_healthy_at_end"])})
                if report["outcome"] not in EXPECTED.get(sid, {report["outcome"]}):
                    failures.append(f"{sid}: unexpected outcome {report['outcome']}")
                if not report["cleanup_ok"] or not report["system_healthy_at_end"]:
                    failures.append(f"{sid}: the system was not left clean and healthy")
                if report["incident_id"]:
                    iid = report["incident_id"]
                    diag = next((d for d in client.get(f"{api}/api/incidents/{iid}/decisions").json() if d["agent"] == "diagnosis"), None)
                    hyp = diag and diag["output"].get("hypothesis_testing")
                    inc = client.get(f"{api}/api/incidents/{iid}").json()
                    log(f"  faults ({len(inc['faults'])}): {[(f['fault_id'], f['root_cause'], f['status'], f['verification_status']) for f in inc['faults']]} recovery_state={inc['recovery_state']}")
                    log(f"  agents_recovered={report['agents_recovered']} cleanup_repaired={report['cleanup_repaired']}")
                    log(f"  hypotheses: {[(h['service'], h['score']) for h in (hyp or {}).get('hypotheses', [])]} changed={hyp and hyp['ranking_changed']} "
                        f"inconclusive={hyp and hyp['inconclusive']} tests={len((hyp or {}).get('tests', []))}")
                    if not hyp or len(hyp["hypotheses"]) < 2:
                        failures.append(f"{sid}: fewer than two hypotheses were weighed")
                    traces = client.get(f"{api}/api/incidents/{iid}/traces").json()
                    log(f"  traces: configured={traces['configured']} available={traces['available']} count={len(traces['traces'])} matching={len(traces['matching'])}")
                    kinds = sorted({e["kind"] for e in (diag or {}).get("input_summary", {}).get("evidence", [])})
                    log(f"  evidence kinds: {kinds}")
                    if traces["available"] and traces["traces"] and "trace" not in kinds:
                        log("  (note: traces exist but none were collected as evidence)")
                    for rep in client.get(f"{api}/api/incidents/{iid}/simulations").json():
                        log(f"  simulation {rep['simulation_id']}: decision={rep['decision']} selected={rep['selected_plan_id']} plans={[(p['plan_id'], p['label'], p['status']) for p in rep['plans']]} "
                            f"real={rep['real']['safety_decision']}/{rep['real']['recovery']}/{rep['real']['verification']}")
                        if any(p["sandbox_project"] and not p["cleaned_up"] for p in rep["plans"]):
                            failures.append(f"{sid}: a simulation sandbox was not cleaned up")
                    similar = client.get(f"{api}/api/incidents/{iid}/similar").json()
                    log(f"  similar past incidents: {[(m['record']['incident_id'], m['similarity']) for m in similar['matches']]}")
                exp = client.get(f"{api}/api/chaos/experiments/{eid}/export?format=csv")
                if exp.status_code != 200 or "fault_cleared" not in exp.text:
                    failures.append(f"{sid}: CSV export incomplete")
                if not stack.wait_until(stack.system_is_healthy, 60, 3):
                    failures.append(f"{sid}: system not healthy after the experiment")
                time.sleep(45)  # let old errors leave the metric window before the next experiment
            records = client.get(f"{api}/api/memory").json()
            log(f"incident memory holds {len(records)} record(s): {[(r['incident_id'], r['outcome']) for r in records]}")
            log(f"LLM calls: {json.dumps({k: client.get(f'{api}/api/llm/status').json().get(k) for k in ('state', 'requests', 'cache_hits', 'failures')})}")
    finally:
        if args.keep_running:
            log("leaving backend and traffic running (stop them yourself); the lab still refuses non-local requests")
        else:
            for p in reversed(procs):
                stack.terminate(p)
        stack.reset_system()
        if not args.keep_running:
            try:
                tmp.cleanup()
            except OSError:
                pass
    for r in ROWS:
        log(f"RUN {r['scenario']}: outcome={r['outcome']} mttd={r['mttd_s']}s total={r['duration_s']}s rca={r['hits']}/{r['candidates']} clean={r['clean']} actions={r['actions']}")
    if failures:
        log("FAILED:\n  " + "\n  ".join(failures))
        return 1
    log("all checked scenarios ended as expected and left the system clean")
    return 0


if __name__ == "__main__":
    sys.exit(main())
