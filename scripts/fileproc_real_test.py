"""REAL (Docker) smoke run of the third system through the UNCHANGED agents: Chaos Lab scenarios on the file-processing demo, MOCK LLM.

Needs ``docker compose -f compose.yaml up -d`` (Prometheus) and ``docker compose -f compose.fileproc.yaml up -d --build``.
Isolated: synthetic files, its own Redis, nothing of the other systems is touched. Prints one line per scenario; the exit code is 0
only when every scenario ended with a clean, healthy system (the OUTCOME itself is reported, not forced).

  backend\.venv\Scripts\python.exe scripts\fileproc_real_test.py --scenarios fileproc_worker_crash,fileproc_worker_stuck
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

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.experiments import stack  # noqa: E402

API = "http://127.0.0.1:8000"
EXECUTOR = "http://127.0.0.1:8200"
ENTRY = "http://127.0.0.1:8400/process-test"


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def traffic(stop: threading.Event) -> None:
    with httpx.Client(timeout=8.0) as c:
        while not stop.is_set():
            try:
                c.get(ENTRY)
            except httpx.HTTPError:
                pass
            time.sleep(0.4)


def approver(stop: threading.Event, approved: list[str]) -> None:
    """TEST ONLY (local machine, isolated stack): plays the human operator for incidents of the file-processing system, nothing else."""
    with httpx.Client(timeout=8.0) as c:
        while not stop.is_set():
            try:
                for a in c.get(f"{API}/api/approvals", params={"status": "pending"}).json():
                    inc = c.get(f"{API}/api/incidents/{a['incident_id']}").json()
                    if inc.get("system_id") != "file-processing-demo":
                        continue
                    r = c.post(f"{API}/api/approvals/{a['approval_id']}/approve", json={"decided_by": "test-operator", "note": "scripted approval in the isolated test stack"})
                    if r.status_code == 200:
                        approved.append(a["approval_id"])
                        log(f"  [test operator] approved {a['approval_id']} ({a['action'].get('type')} -> {a['action'].get('target')}, risk {a['risk'].get('level')})")
            except Exception:  # noqa: BLE001
                pass
            time.sleep(2)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenarios", default="fileproc_worker_crash")
    ap.add_argument("--timeout-s", type=float, default=300)
    ap.add_argument("--approve", action="store_true", help="test only: approve pending requests of the file-processing system (plays the operator)")
    args = ap.parse_args()
    if not stack.http_ok("http://127.0.0.1:8400/health"):
        log("the file-processing stack is not up: docker compose -f compose.fileproc.yaml up -d --build")
        return 1
    tmp = tempfile.TemporaryDirectory()
    procs: list[subprocess.Popen] = []
    stop = threading.Event()
    failures: list[str] = []
    try:
        procs.append(subprocess.Popen([sys.executable, "-m", "uvicorn", "executor.main:app", "--port", "8200", "--log-level", "warning"], cwd=ROOT / "recovery-executor",
                                      env={**os.environ, "EXECUTOR_AUDIT_DB": str(Path(tmp.name) / "audit.db")}))
        env = {**os.environ, "PYTHONPATH": str(ROOT / "backend"), "FAULTPROOF_DB_PATH": str(Path(tmp.name) / "lab.db"), "FAULTPROOF_EXECUTOR_URL": EXECUTOR,
               "LLM_PROVIDER": "mock", "FAULTPROOF_CHAOS_LAB": "1", "FAULTPROOF_MEMORY_DB": str(Path(tmp.name) / "memory.db")}
        procs.append(subprocess.Popen([sys.executable, "-m", "uvicorn", "app.main:app", "--port", "8000", "--log-level", "warning"], cwd=ROOT / "backend", env=env))
        threading.Thread(target=traffic, args=(stop,), daemon=True).start()
        if args.approve:
            threading.Thread(target=approver, args=(stop, []), daemon=True).start()
        if not stack.wait_until(lambda: stack.http_ok(f"{API}/api/health") and stack.http_ok(f"{EXECUTOR}/health"), 60):
            log("backend or executor did not start")
            return 1
        log("warming up (25 s) ...")
        time.sleep(25)
        with httpx.Client(timeout=10.0) as client:
            for sid in [s.strip() for s in args.scenarios.split(",")]:
                log(f"=== {sid} ===")
                start = client.post(f"{API}/api/chaos/experiments", json={"scenario_id": sid})
                if start.status_code != 202:
                    failures.append(f"{sid}: start refused {start.status_code} {start.text[:150]}")
                    continue
                eid = start.json()["experiment_id"]
                deadline = time.time() + args.timeout_s
                detail: dict = {}
                while time.time() < deadline:
                    detail = client.get(f"{API}/api/chaos/experiments/{eid}").json()
                    if detail["status"] != "running":
                        break
                    time.sleep(3)
                else:
                    client.post(f"{API}/api/chaos/experiments/{eid}/stop")
                    end = time.time() + 120  # the stop is asynchronous: wait until the lab is free, or the next scenario is refused with 409
                    while time.time() < end and client.get(f"{API}/api/chaos/experiments/{eid}").json()["status"] == "running":
                        time.sleep(2)
                    failures.append(f"{sid}: did not finish in {args.timeout_s:.0f}s")
                    continue
                r = detail["report"]
                log(f"  outcome={r['outcome']} detected={r['detected']} mttd={r['mttd_s']}s candidates={r['rca_candidates']} hits={r['rca_hits']} "
                    f"healthy_end={r['system_healthy_at_end']} cleanup_ok={r['cleanup_ok']} agents_recovered={r.get('agents_recovered')}")
                if r["incident_id"]:
                    inc = client.get(f"{API}/api/incidents/{r['incident_id']}").json()
                    log(f"  recovery_state={inc['recovery_state']} verification={inc.get('verification_status')} faults={[(f['root_cause'], f['status']) for f in inc['faults']]}")
                    decisions = client.get(f"{API}/api/incidents/{r['incident_id']}/decisions").json()
                    for d in decisions:  # compact timeline: what each agent decided, in order (to explain a contradicting final state)
                        o = d.get("output") or {}
                        i = d.get("input") or {}
                        log(f"  . {str(d.get('created_at') or d.get('at') or '')[11:23]} {d['agent']:<12} attempt={d.get('attempt')} status={d.get('status')} scope={i.get('scope')} state={o.get('state')} verified={o.get('verified')} fault_ids={o.get('fault_ids') or i.get('fault_ids')}")
                    for d in decisions:
                        if d["agent"] in ("planning", "safety", "verification"):
                            log(f"  {d['agent']}: {str(d['output'])[:(1400 if d['agent'] == 'verification' else 420)]}")
                    try:
                        av = client.get(f"{API}/api/incidents/{r['incident_id']}/async").json()
                        log(f"  async at diagnosis: {str(av.get('at_diagnosis'))[:300]}")
                        for v in av.get("verifications", []):
                            log(f"  async verification: {str(v)[:700]}")
                    except Exception as exc:  # noqa: BLE001
                        log(f"  (async endpoint: {exc})")
                    try:
                        rca = client.get(f"{API}/api/incidents/{r['incident_id']}/rca").json()
                        if rca.get("available"):
                            x = rca["rca"]
                            log(f"  rca verdict: {x['verdict']['state']} top={x['verdict']['top']} reasons={x['verdict']['reasons']}")
                            log(f"  rca roles: {[(c['service'], c['role'], c['basis']) for c in x['causal']['roles']]}")
                            log("  rca quality: " + ", ".join(k + ": " + str(v["score"]) + " " + v["verdict"] + " " + str(v["independent_sources"]) + "src" for k, v in x["quality"].items()))
                            log(f"  rca diagnosis: initial={x['diagnosis']['initial']['top']} final={x['diagnosis']['final']['top']} changed={x['diagnosis']['changed']} history={[(h['round'], h['final_top'], h['state']) for h in x['history']]} feedback={[(f['outcome'], f['service']) for f in x['feedback']]}")
                            log(f"  rca temporal: {x['temporal']['onsets'][:3]} notes={x['temporal']['notes'][:3]}")
                        else:
                            log(f"  rca: not available ({rca.get('reason')})")
                    except Exception as exc:  # noqa: BLE001
                        log(f"  (rca endpoint: {exc})")
                    try:
                        slo = client.get(f"{API}/api/incidents/{r['incident_id']}/slo").json()
                        log(f"  slo verification: {str(slo)[:240]}")
                    except Exception as exc:  # noqa: BLE001
                        log(f"  (slo endpoint: {exc})")
                if r["incident_id"]:
                    time.sleep(20)  # does the incident change after the lab has declared the run finished?
                    inc2 = client.get(f"{API}/api/incidents/{r['incident_id']}").json()
                    log(f"  20 s later: recovery_state={inc2['recovery_state']} verification={inc2.get('verification_status')} status={inc2.get('status')} faults={[(f['root_cause'], f['status']) for f in inc2['faults']]}")
                if not r["cleanup_ok"] or not r["system_healthy_at_end"]:
                    failures.append(f"{sid}: system not left clean and healthy")
                time.sleep(45)
    finally:
        stop.set()
        for p in reversed(procs):
            stack.terminate(p)
        try:
            tmp.cleanup()
        except OSError:
            pass
    log("FAILED:\n  " + "\n  ".join(failures) if failures else "all scenarios left the system clean")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
