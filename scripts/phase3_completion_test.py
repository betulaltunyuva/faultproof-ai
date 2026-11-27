"""Phase 3 completion test: a failure is analysed automatically, with evidence-backed candidates.

Needs Docker Desktop with ``docker compose up -d`` already running. The script starts its own
backend (temporary database, port 8010) and the traffic script, stops
``demo-redis``, then checks that:

* Monitoring opens an incident and the Orchestrator runs Diagnosis -> Planning on its own;
* the incident has at least two root-cause candidates, each with evidence ids;
* every evidence id matches a record that was really collected (log ids are also looked up in
  the live service ``/logs``; metric ids in the evidence stored with the Diagnosis decision);
* the Planning proposal and every agent decision were recorded.

Redis is started again at the end.

Usage (repo root):
    backend\\.venv\\Scripts\\python.exe scripts\\phase3_completion_test.py                    # mock LLM
    backend\\.venv\\Scripts\\python.exe scripts\\phase3_completion_test.py --provider gemini  # real model

With ``--provider gemini`` the model and API key come from ``.env`` (LLM_MODEL, LLM_API_KEY).
Checks that depend on what the model happens to answer (top candidate, proposed action) are then
reported as INFO instead of PASS/FAIL; the structural checks stay strict.
"""

from __future__ import annotations

import argparse
import json
import os
import re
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
BASELINE_S = 25
DETECT_TIMEOUT_S = 90
ANALYSIS_TIMEOUT_S = 60
REAL_ANALYSIS_TIMEOUT_S = 240  # real models are slower and may be rate limited and retried
RESOLVE_TIMEOUT_S = 120
LOG_ID = re.compile(r"^(?P<service>[a-z0-9_-]+)-LOG-\d+$")

failures: list[str] = []


def check(ok: bool, label: str) -> bool:
    print(f"  [{'PASS' if ok else 'FAIL'}] {label}", flush=True)
    if not ok:
        failures.append(label)
    return ok


def info(ok: bool, label: str) -> None:
    """Report a model-dependent observation without failing the run."""
    print(f"  [{'OK  ' if ok else 'INFO'}] {label}", flush=True)


def docker(*args: str) -> None:
    subprocess.run(["docker", *args], check=True, capture_output=True, text=True)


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


def get_json(client: httpx.Client, path: str, **params: str) -> object:
    return client.get(f"{API}{path}", params=params).json()


def api_up(client: httpx.Client) -> bool | None:
    try:
        return True if client.get(f"{API}/api/health").status_code == 200 else None
    except httpx.HTTPError:
        return None


def evidence_exists(client: httpx.Client, evidence_id: str, recorded: set[str], logs_urls: dict[str, str]) -> bool:
    """An id must be in the evidence stored with the decision; log ids must also exist in the live /logs."""
    if evidence_id not in recorded:
        return False
    match = LOG_ID.match(evidence_id)
    if not match:  # metric evidence: it exists only as a recorded reading
        return evidence_id.startswith("metric:")
    url = logs_urls.get(match["service"])
    if url is None:
        return False
    records = client.get(url, params={"limit": 500}).json()["records"]
    return any(r["id"] == evidence_id for r in records)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--provider", choices=["mock", "gemini"], default="mock")
    provider = parser.parse_args().provider
    real = provider != "mock"
    analysis_timeout = REAL_ANALYSIS_TIMEOUT_S if real else ANALYSIS_TIMEOUT_S
    soft = info if real else check

    print(f"== Preconditions (LLM provider: {provider})")
    with httpx.Client(timeout=3.0) as client:
        try:
            ok = client.get("http://127.0.0.1:8100/checkout-test").status_code == 200
        except httpx.HTTPError:
            ok = False
        if not check(ok, "demo stack answers a checkout (docker compose up -d)"):
            return 1

    tmp = tempfile.TemporaryDirectory()
    env = {**os.environ, "FAULTPROOF_DB_PATH": str(Path(tmp.name) / "completion.db"), "LLM_PROVIDER": provider,
           "FAULTPROOF_EXECUTOR_URL": ""}  # phase 3 is analysis only: never recover anything here
    backend = subprocess.Popen(
        [PYTHON, "-m", "uvicorn", "app.main:app", "--port", "8010", "--log-level", "warning"],
        cwd=ROOT / "backend", env=env,
    )
    traffic = subprocess.Popen([PYTHON, str(ROOT / "scripts" / "traffic.py"), "--rate", "5"], cwd=ROOT)
    redis_stopped = False
    try:
        with httpx.Client(timeout=5.0) as client:
            if not check(wait_until(lambda: api_up(client), 30) is not None, "backend started"):
                return 1

            print(f"== Baseline: healthy system for {BASELINE_S}s must produce no incident")
            time.sleep(BASELINE_S)
            check(get_json(client, "/api/incidents", system_id=SYSTEM_ID) == [], "no incident while everything is healthy")

            print("== Stopping demo-redis")
            docker("stop", "demo-redis")
            redis_stopped = True
            t0 = time.monotonic()

            found = wait_until(lambda: get_json(client, "/api/incidents", system_id=SYSTEM_ID, status="open"), DETECT_TIMEOUT_S)
            if not check(bool(found), f"Monitoring opened an incident within {DETECT_TIMEOUT_S}s"):
                return 1
            incident_id = found[0]["incident_id"]  # type: ignore[index]
            print(f"  {incident_id} opened after {time.monotonic() - t0:.0f}s")

            def analysis_done() -> list[dict] | None:
                decisions = get_json(client, f"/api/incidents/{incident_id}/decisions")
                return decisions if any(d["agent"] == "orchestrator" for d in decisions) else None  # type: ignore[union-attr]

            decisions = wait_until(analysis_done, analysis_timeout, step_s=1.0)
            if not check(decisions is not None, f"Orchestrator finished the analysis within {analysis_timeout}s"):
                return 1
            print(f"  analysis finished {time.monotonic() - t0:.0f}s after redis was stopped")

            incident = get_json(client, f"/api/incidents/{incident_id}")
            for d in decisions:  # type: ignore[union-attr]
                if d["status"] != "ok":
                    print(f"  note: {d['agent']} attempt {d['attempt']} -> {d['status']}: {str(d['output'])[:300]}")
            by_agent = {d["agent"]: d for d in decisions}  # type: ignore[union-attr]
            orchestrator_result = by_agent["orchestrator"]["output"]
            if not check(orchestrator_result["result"] == "completed",
                         f"analysis completed (diagnosis attempts={orchestrator_result['diagnosis_attempts']}, "
                         f"planning attempts={orchestrator_result['planning_attempts']})"):
                print(f"  failed at stage: {orchestrator_result['failed_stage']}")
                return 1
            print("== Diagnosis")
            candidates = incident["root_cause_candidates"]  # type: ignore[index]
            for rank, c in enumerate(candidates, 1):
                print(f"  #{rank} {c['service']}: {c['reason']}")
                print(f"      evidence_ids: {c['evidence_ids']}")
            for u in by_agent["diagnosis"]["output"]["uncertainties"]:
                print(f"  uncertainty: {u}")

            check(len(candidates) >= 2, "at least 2 root-cause candidates")
            check(all(c["evidence_ids"] for c in candidates), "every candidate has evidence_ids")
            soft(candidates[0]["service"] == "redis", "top candidate is redis (the stopped container)")

            recorded = {e["id"] for e in by_agent["diagnosis"]["input_summary"]["evidence"]}
            systems = get_json(client, "/api/systems")
            logs_urls = {s["id"]: s["logs_url"] for sys_ in systems for s in sys_["services"] if s.get("logs_url")}  # type: ignore[union-attr]
            all_ids = [i for c in candidates for i in c["evidence_ids"]]
            missing = [i for i in all_ids if not evidence_exists(client, i, recorded, logs_urls)]
            check(not missing, f"all {len(all_ids)} evidence ids match collected log/metric records" + (f" (missing: {missing})" if missing else ""))
            soft(any(i.startswith("metric:") for i in all_ids) and any(LOG_ID.match(i) for i in all_ids),
                  "candidates cite both log and metric evidence")

            print("== Planning")
            action = incident["proposed_action"]  # type: ignore[index]
            print(f"  proposed_action: {json.dumps(action)}")
            for opt in by_agent["planning"]["output"]["options"]:
                print(f"  option: {opt['type']} -> {opt['target']} (allowed_by_system={opt['allowed_by_system']})")
            check(action is not None, "a proposed_action was recorded on the incident")
            soft(action == {"type": "restart", "target": "demo-redis"}, "proposed_action is restart demo-redis")
            check(all("allowed_by_system" in o for o in by_agent["planning"]["output"]["options"]),
                  "allowed_actions membership was recorded for every option")

            print("== Recorded decisions")
            for d in decisions:  # type: ignore[union-attr]
                print(f"  {d['created_at']}  {d['agent']:<12} attempt={d['attempt']} status={d['status']}")
            check([(d["agent"], d["status"]) for d in decisions] == [("diagnosis", "ok"), ("planning", "ok"), ("orchestrator", "ok")],  # type: ignore[union-attr]
                  "diagnosis, planning and orchestrator decisions were recorded with status ok")
            check(all(d["input_summary"] and d["output"] and d["created_at"] for d in decisions),  # type: ignore[union-attr]
                  "every decision has input summary, output and time")
            check(incident["safety_decision"] == "pending" and incident["recovery_status"] == "not_started",  # type: ignore[index]
                  "nothing was executed (safety/recovery untouched)")

            print("== Starting demo-redis again")
            docker("start", "demo-redis")
            redis_stopped = False
            resolved = wait_until(lambda: get_json(client, "/api/incidents", system_id=SYSTEM_ID, status="resolved"), RESOLVE_TIMEOUT_S)
            check(bool(resolved), f"incident resolved after recovery within {RESOLVE_TIMEOUT_S}s")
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
