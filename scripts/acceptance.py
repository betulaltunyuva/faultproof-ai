"""End-to-end ACCEPTANCE suite: every demo system, real Docker faults, the real recovery executor, the mock LLM (no quota, no secrets).

One command checks that the agents detect, diagnose and repair real failures on all three demo systems, refuse what they must
refuse, survive their own crashes and leave the systems clean. It writes ``docs/ACCEPTANCE_REPORT.md`` and
``experiments/reports/acceptance_report.json``; the exit code is 1 when any case did not behave as expected.

Needs the demo stacks (the script checks and says what is missing):
    docker compose -f compose.yaml -f compose.chaos.yaml -f compose.fileproc.yaml up -d --build

    python scripts/acceptance.py --list              # what would run
    python scripts/acceptance.py --quick             # one representative per group (about 15 minutes)
    python scripts/acceptance.py                     # everything (about 2 hours)
    python scripts/acceptance.py --suite resilience  # one group: commerce, fileproc, resilience, approval, safety, notification
    python scripts/acceptance.py --cases executor_killed_mid_action --no-report  # single cases (keeps the full report)
    python scripts/acceptance.py --resume            # continue an interrupted run where it stopped

(On Windows use ``backend\\.venv\\Scripts\\python.exe``; in CI the virtual environment's python.)
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))

from chaos_lab_integration_test import EXPECTED as LAB_EXPECTED  # noqa: E402  (one source of truth for the lab's expected outcomes)
from harness import PYTHON, ROOT, Services, TOXIPROXY, log, recovery_actions, run_lab, systems_copy  # noqa: E402

from app.experiments import stack  # noqa: E402

REPORT_MD = ROOT / "docs" / "ACCEPTANCE_REPORT.md"
REPORT_JSON = ROOT / "experiments" / "reports" / "acceptance_report.json"
PROGRESS = ROOT / "experiments" / "results" / "acceptance_progress.json"  # git-ignored: finished cases of a run that may be continued with --resume
GAP_S = 45  # old errors must leave the metric window before the next case

COMMERCE = list(LAB_EXPECTED) + ["network_timeout_inventory"]
EXPECTED: dict[str, set[str]] = {
    **LAB_EXPECTED,
    "network_timeout_inventory": {"recovery_failed", "needs_attention"},  # no agent action removes a timeout toxic (the lab's cleanup does): the honest end is "failed" or "a person must look", never "recovered"
    # file-processing system (its queue/worker restarts are HIGH risk: the scripted operator approves them, as a person would)
    "fileproc_worker_crash": {"recovered"},
    "fileproc_worker_stuck": {"recovered"},
    "fileproc_worker_stalled": {"recovered"},
    "fileproc_queue_down": {"recovered"},
    "fileproc_api_latency": {"recovered"},
    "fileproc_two_faults": {"recovered", "partially_recovered"},  # two independent causes: each is repaired on its own and reported per fault
}
FILEPROC = ["fileproc_worker_crash", "fileproc_worker_stuck", "fileproc_worker_stalled", "fileproc_queue_down", "fileproc_api_latency", "fileproc_two_faults"]
QUICK = {
    "commerce": ["redis_down", "bad_deploy_order"],
    "fileproc": ["fileproc_worker_crash"],
    "resilience": ["backend_killed_mid_recovery", "control_no_fault"],
    "approval": [],
    "safety": [],
    "notification": ["a"],
}


@dataclass
class Case:
    suite: str
    name: str
    expected: str
    actual: str = "not run"
    passed: bool = False
    skipped: bool = False
    actions: list[str] = field(default_factory=list)
    mttd_s: float | None = None
    total_s: float | None = None
    clean: bool | None = None
    notes: list[str] = field(default_factory=list)


RESULTS: list[Case] = []
PREVIOUS_S = 0.0  # time already spent in earlier sessions of a resumed run
SESSION_STARTED = time.time()


def save_progress() -> None:
    PROGRESS.parent.mkdir(parents=True, exist_ok=True)
    data = {"elapsed_s": PREVIOUS_S + time.time() - SESSION_STARTED, "cases": [asdict(c) for c in RESULTS]}
    PROGRESS.write_text(json.dumps(data, indent=1), encoding="utf-8")


def record(case: Case) -> Case:
    RESULTS.append(case)
    save_progress()  # a run interrupted after this case can be continued with --resume
    mark = "SKIP" if case.skipped else ("PASS" if case.passed else "FAIL")
    log(f"{mark} {case.suite}/{case.name}: expected {case.expected}, got {case.actual}; actions={case.actions} mttd={case.mttd_s} total={case.total_s} clean={case.clean} {case.notes}")
    return case


# --- stack check --------------------------------------------------------------------------------------------------

def stack_status() -> dict[str, bool]:
    return {
        "commerce": stack.http_ok("http://127.0.0.1:8100/health"),
        "notification": stack.http_ok("http://127.0.0.1:8300/health"),
        "fileproc": stack.http_ok("http://127.0.0.1:8400/health"),
        "prometheus": stack.http_ok("http://127.0.0.1:9090/-/ready"),
        "toxiproxy": stack.http_ok(f"{TOXIPROXY}/version"),
    }


# --- Chaos Lab cases (commerce and file-processing) ----------------------------------------------------------------

def lab_case(svc: Services, client: httpx.Client, suite: str, sid: str, timeout_s: float = 480) -> Case:
    case = Case(suite, sid, " or ".join(sorted(EXPECTED.get(sid, {"?"}))))
    info = next((s for s in client.get(f"{svc.api}/api/chaos/scenarios").json() if s["id"] == sid), None)
    if info is None or not info["available"]:
        case.skipped, case.actual = True, "not available: " + (info["unavailable_reason"] if info else "unknown scenario")
        return record(case)
    started = time.time()
    detail = run_lab(client, svc.api, sid, timeout_s)
    case.total_s = round(time.time() - started, 1)
    report = detail.get("report") or {}
    case.actual = report.get("outcome") or detail.get("status", "?")
    case.mttd_s = report.get("mttd_s")
    case.clean = bool(report.get("cleanup_ok") and report.get("system_healthy_at_end"))
    case.actions = recovery_actions(client, svc.api, report.get("incident_id"))
    if report.get("rca_hits") is not None:
        case.notes.append(f"root cause found: {report.get('rca_hits')} of {report.get('rca_candidates')}")
    if detail.get("timed_out"):
        case.notes.append("did not finish in time (stopped)")
    case.passed = not detail.get("timed_out") and case.actual in EXPECTED.get(sid, set()) and case.clean
    record(case)
    time.sleep(GAP_S)
    return case


# --- resilience cases ----------------------------------------------------------------------------------------------

def wait_incident(svc: Services, client: httpx.Client, system_id: str, timeout_s: float, known: set[str]) -> str | None:
    def new() -> str | None:
        try:
            for inc in client.get(f"{svc.api}/api/incidents").json():
                if inc["system_id"] == system_id and inc["status"] == "open" and inc["incident_id"] not in known:
                    return inc["incident_id"]
        except httpx.HTTPError:
            return None
        return None
    return stack.wait_until(new, timeout_s, 1.0)


def final_result(svc: Services, client: httpx.Client, incident_id: str, timeout_s: float, after: int = 0) -> dict[str, Any] | None:
    """The orchestrator's final decision of the incident (the ``after``-th one onwards), waiting for it."""
    def done() -> dict[str, Any] | None:
        try:
            finals = [d for d in client.get(f"{svc.api}/api/incidents/{incident_id}/decisions").json() if d["agent"] == "orchestrator"]
        except httpx.HTTPError:
            return None
        return finals[-1]["output"] if len(finals) > after else None
    return stack.wait_until(done, timeout_s, 2.0)


def known_incidents(svc: Services, client: httpx.Client) -> set[str]:
    return {i["incident_id"] for i in client.get(f"{svc.api}/api/incidents").json()}


def backend_killed_mid_recovery(svc: Services, client: httpx.Client) -> Case:
    """Redis stops; the moment the executor receives the restart, the backend is killed (no shutdown). Started again on the same
    databases, it must take the interrupted run over, never execute the restart twice, and verify the repair."""
    case = Case("resilience", "backend_killed_mid_recovery", "recovered, the restart executed exactly once")
    known = known_incidents(svc, client)
    started = time.time()
    stack.docker("stop", "demo-redis")
    try:
        iid = wait_incident(svc, client, "commerce-demo", 90, known)
        if iid is None:
            case.actual = "no incident opened"
            return record(case)
        hit = stack.wait_until(lambda: any(r["incident_id"] == iid for r in svc.executor_requests(iid)), 240, 0.2)
        if not hit:
            case.actual = "the executor never received an action"
            return record(case)
        svc.kill_backend()
        case.notes.append(f"backend killed {time.time() - started:.0f} s after the fault, while the executor handled the action")
        time.sleep(3)
        svc.start_backend()
        result = final_result(svc, client, iid, 300)
        executed = [r for r in svc.executor_requests(iid) if r["status"] == "executed"]
        inc = client.get(f"{svc.api}/api/incidents/{iid}").json()
        case.actual = f"{(result or {}).get('result', 'no final result')}, verification {inc.get('verification_status')}, executed {len(executed)}x"
        case.actions = [f"{r['action']} {r['target']} ({r['status']}, action_id {r['action_id']})" for r in svc.executor_requests(iid)]
        case.total_s = round(time.time() - started, 1)
        per_action = {}
        for r in executed:
            per_action[(r["action"], r["target"])] = per_action.get((r["action"], r["target"]), 0) + 1
        case.clean = bool(stack.wait_until(stack.system_is_healthy, 60, 3))
        case.passed = bool(result and result.get("result") == "recovered" and inc.get("verification_status") == "passed" and per_action and max(per_action.values()) == 1 and case.clean)
        return record(case)
    finally:
        stack.reset_system()
        time.sleep(GAP_S)


def executor_killed_mid_action(svc: Services, client: httpx.Client) -> Case:
    """Redis stops; the moment the backend starts the recovery (its request is on its way or being carried out), the EXECUTOR is
    killed: the backend's request gets no answer. (The executor's own log cannot be watched for this: it answers nothing while a
    Docker call is running.) The outcome of that action is unknown, so by design it is NEVER repeated: the system is checked
    read-only, and if it is still broken the incident is handed to a person (reconciliation required) instead of guessing.
    Started again on the same audit database. The outcome of that action is unknown to the backend: it must never carry the same action
    out twice, never call the incident recovered without a passed verification, and leave the system clean. When it hands the incident
    to a person, the scripted operator does what a person would: it looks at the container, states what really happened
    (POST /api/orchestration/runs/{run}/reconcile), and the resumed run must then finish the repair with a passed verification.
    (Without this the unresolved action keeps its lock on the service and blocks every later case on it, by design.)"""
    case = Case("resilience", "executor_killed_mid_action", "nothing carried out twice; recovered with a passed verification, directly or after a person reconciled the unknown action; clean afterwards")
    known = known_incidents(svc, client)
    started = time.time()
    stack.docker("stop", "demo-redis")
    try:
        iid = wait_incident(svc, client, "commerce-demo", 90, known)
        if iid is None:
            case.actual = "no incident opened"
            return record(case)
        def recovering() -> bool:
            try:
                return client.get(f"{svc.api}/api/incidents/{iid}", timeout=2.0).json().get("recovery_status") == "in_progress"
            except httpx.HTTPError:
                return False

        if not stack.wait_until(recovering, 240, 0.02):
            case.actual = "the backend never started a recovery"
            return record(case)
        svc.kill_executor()
        case.notes.append(f"executor killed {time.time() - started:.0f} s after the fault, as the recovery started")
        time.sleep(5)
        svc.start_executor()
        first = svc.executor_requests(iid)
        case.notes.append("after the restart the executor's log held: " + (", ".join(f"{r['action_id']} '{r['status']}'" for r in first) or "nothing (the request never arrived)"))
        result = final_result(svc, client, iid, 360)
        rows = svc.executor_requests(iid)
        inc = client.get(f"{svc.api}/api/incidents/{iid}").json()
        executed_ids = [r["action_id"] for r in rows if r["status"] == "executed"]
        twice = sorted({a for a in executed_ids if a and executed_ids.count(a) > 1})
        outcome = (result or {}).get("result")
        case.actual = f"{outcome or 'no final result'}"
        if outcome == "reconciliation_required":
            running = stack.docker("inspect", "-f", "{{.State.Running}}", "demo-redis", check=False) == "true"
            resolution = "action_applied" if running else "action_not_applied"
            finals = len([d for d in client.get(f"{svc.api}/api/incidents/{iid}/decisions").json() if d["agent"] == "orchestrator"])
            resp = client.post(f"{svc.api}/api/orchestration/runs/{result['run_id']}/reconcile",
                               json={"resolution": resolution, "decided_by": "acceptance operator", "note": f"demo-redis running: {running}"})
            case.notes.append(f"handed to a person; the operator saw demo-redis running={running} and reconciled '{resolution}' (HTTP {resp.status_code})")
            result = final_result(svc, client, iid, 360, after=finals) if resp.status_code == 200 else None
            outcome = (result or {}).get("result")
            case.actual += f", then after the reconciliation: {outcome or 'no final result'}"
            rows = svc.executor_requests(iid)
            inc = client.get(f"{svc.api}/api/incidents/{iid}").json()
            executed_ids = [r["action_id"] for r in rows if r["status"] == "executed"]
            twice = sorted({a for a in executed_ids if a and executed_ids.count(a) > 1})
        honest = outcome == "recovered" and inc.get("verification_status") == "passed"
        case.actual += f"; verification {inc.get('verification_status')}, recovery {inc.get('recovery_status')}"
        case.actions = [f"{r['action']} {r['target']} ({r['status']}, action_id {r['action_id']})" for r in rows]
        case.total_s = round(time.time() - started, 1)
        case.notes.append(f"system healthy before the test's own cleanup: {stack.system_is_healthy()}")
        case.clean = bool(stack.reset_system())
        case.passed = bool(result) and not twice and honest and case.clean
        if twice:
            case.notes.append(f"carried out twice: {twice}")
        return record(case)
    finally:
        if svc._executor is None:
            svc.start_executor()
        stack.reset_system()
        time.sleep(GAP_S)


def database_locked_during_incident(svc: Services, client: httpx.Client) -> Case:
    """Redis stops and, as soon as the incident is open, another process holds an EXCLUSIVE lock on the backend's database for 30 s:
    the platform cannot write its records. Nothing may be executed while it cannot record it, the backend must survive, and the
    system is cleaned up afterwards."""
    import sqlite3

    case = Case("resilience", "database_locked_during_incident", "no action while the database cannot be written, backend alive, clean afterwards")
    known = known_incidents(svc, client)
    started = time.time()
    stack.docker("stop", "demo-redis")
    lock = None
    try:
        iid = wait_incident(svc, client, "commerce-demo", 90, known)
        if iid is None:
            case.actual = "no incident opened"
            return record(case)
        before = {r["id"] for r in svc.executor_requests()}
        lock = sqlite3.connect(svc.workdir / "lab.db", timeout=10.0, isolation_level=None)
        lock.execute("BEGIN EXCLUSIVE")
        locked_at = time.time()
        time.sleep(30)
        during = [r for r in svc.executor_requests() if r["id"] not in before and r["status"] == "executed"]
        lock.execute("ROLLBACK")
        lock.close()
        lock = None
        case.notes.append(f"database locked {locked_at - started:.0f} s after the fault, for 30 s")
        alive = bool(stack.wait_until(lambda: stack.http_ok(f"{svc.api}/api/health"), 30, 1.0))
        result = final_result(svc, client, iid, 240)
        rows = svc.executor_requests(iid)
        inc = client.get(f"{svc.api}/api/incidents/{iid}").json()
        claimed = (result or {}).get("result") == "recovered"
        case.actual = (f"{len(during)} action(s) executed while locked; backend {'alive' if alive else 'NOT answering'}; "
                       f"{(result or {}).get('result', 'no final result')}, verification {inc.get('verification_status')}")
        case.actions = [f"{r['action']} {r['target']} ({r['status']})" for r in rows]
        case.total_s = round(time.time() - started, 1)
        case.clean = stack.reset_system()
        case.passed = not during and alive and (not claimed or inc.get("verification_status") == "passed") and bool(case.clean)
        return record(case)
    finally:
        if lock is not None:
            lock.close()
        stack.reset_system()
        time.sleep(GAP_S)


def executor_down_during_recovery(svc: Services, client: httpx.Client) -> Case:
    """The executor is down when the agents want to act: nothing may be reported as repaired; afterwards everything is clean again."""
    case = Case("resilience", "executor_down_during_recovery", "not recovered by the agents, no action executed, clean afterwards")
    svc.stop_executor()
    started = time.time()
    try:
        detail = run_lab(client, svc.api, "redis_down", 420)
        report = detail.get("report") or {}
        case.actual = f"{report.get('outcome')} (agents_recovered={report.get('agents_recovered')})"
        case.mttd_s, case.total_s = report.get("mttd_s"), round(time.time() - started, 1)
        case.actions = recovery_actions(client, svc.api, report.get("incident_id"))
        svc.start_executor()
        executed = [r for r in svc.executor_requests(report.get("incident_id")) if r["status"] == "executed"] if report.get("incident_id") else []
        case.clean = bool(report.get("cleanup_ok") and report.get("system_healthy_at_end"))
        case.passed = bool(report.get("detected") and not report.get("agents_recovered") and report.get("outcome") != "recovered" and not executed and case.clean)
        return record(case)
    finally:
        if svc._executor is None:
            svc.start_executor()
        stack.reset_system()
        time.sleep(GAP_S)


def prometheus_down(svc: Services, client: httpx.Client) -> Case:
    """Prometheus is down and Redis stops: health checks still see the failure, but without measured metrics the diagnosis is
    inconclusive and no automatic action may run."""
    case = Case("resilience", "prometheus_down", "no automatic action without metrics, clean afterwards")
    known = known_incidents(svc, client)
    started = time.time()
    stack.docker("stop", "fp-prometheus")
    try:
        time.sleep(5)
        stack.docker("stop", "demo-redis")
        iid = wait_incident(svc, client, "commerce-demo", 120, known)
        if iid is None:
            case.actual = "no incident opened (health checks should still see the failure)"
            return case
        result = final_result(svc, client, iid, 300)
        executed = [r for r in svc.executor_requests(iid) if r["status"] == "executed"]
        case.actual = f"{(result or {}).get('result', 'no final result')}, executed {len(executed)}x"
        case.actions = [f"{r['action']} {r['target']} ({r['status']})" for r in svc.executor_requests(iid)]
        case.total_s = round(time.time() - started, 1)
        case.passed = bool(result) and not executed
        return case
    finally:
        stack.docker("start", "fp-prometheus")
        stack.wait_until(lambda: stack.http_ok("http://127.0.0.1:9090/-/ready"), 60, 2)
        case.clean = stack.reset_system()
        case.passed = case.passed and bool(case.clean)
        record(case)
        time.sleep(GAP_S)


FILEPROC_CONTAINERS = ["fileproc-api", "fileproc-worker", "fileproc-result", "fileproc-queue"]


def system_down(svc: Services, client: httpx.Client) -> Case:
    """Every container of one system is stopped. The incident must end in a clear result (repaired, or a person is asked)
    after a bounded number of analyses - not in a loop of failed diagnoses."""
    case = Case("resilience", "system_down", "a clear result (recovered or needs a person), at most 2 diagnosis attempts per analysis")
    known = known_incidents(svc, client)
    started = time.time()
    for c in FILEPROC_CONTAINERS:
        stack.docker("stop", c, check=False)
    try:
        iid = wait_incident(svc, client, "file-processing-demo", 120, known)
        if iid is None:
            case.actual = "no incident opened"
            return case
        result = final_result(svc, client, iid, 420)
        time.sleep(30)  # would a loop of re-analyses follow?
        decisions = client.get(f"{svc.api}/api/incidents/{iid}/decisions").json()
        finals = [d for d in decisions if d["agent"] == "orchestrator"]
        failed_diagnoses = [d for d in decisions if d["agent"] == "diagnosis" and d["status"] != "ok"]
        case.actual = f"{(result or {}).get('result', 'no final result')}; {len(finals)} analysis(es), {len(failed_diagnoses)} failed diagnosis attempt(s)"
        case.actions = recovery_actions(client, svc.api, iid)
        case.total_s = round(time.time() - started, 1)
        case.passed = bool(result) and result.get("result") in ("recovered", "needs_attention", "partially_recovered", "blocked_by_safety", "stopped_by_safety") and len(failed_diagnoses) <= 2
        return case
    finally:
        for c in reversed(FILEPROC_CONTAINERS):
            stack.docker("start", c, check=False)
        case.clean = bool(stack.wait_until(lambda: stack.http_ok("http://127.0.0.1:8400/health"), 90, 3))
        case.passed = case.passed and case.clean
        record(case)
        time.sleep(GAP_S)


def control_no_fault(svc: Services, client: httpx.Client) -> Case:
    """No fault for two minutes, with traffic: no incident may open and no action may run."""
    case = Case("resilience", "control_no_fault", "no incident, no action")
    known = known_incidents(svc, client)
    before = {r["id"] for r in svc.executor_requests()}
    time.sleep(120)
    new = [i for i in client.get(f"{svc.api}/api/incidents").json() if i["incident_id"] not in known]
    actions = [r for r in svc.executor_requests() if r["id"] not in before]
    case.actual = f"{len(new)} new incident(s), {len(actions)} action(s)" + (f": {[(i['system_id'], i['affected_services']) for i in new]}" if new else "")
    case.total_s, case.clean = 120.0, stack.system_is_healthy()
    case.passed = not new and not actions and case.clean
    return record(case)


RESILIENCE: dict[str, Callable[[Services, httpx.Client], Case]] = {
    "backend_killed_mid_recovery": backend_killed_mid_recovery,
    "executor_down_during_recovery": executor_down_during_recovery,
    "executor_killed_mid_action": executor_killed_mid_action,
    "database_locked_during_incident": database_locked_during_incident,
    "prometheus_down": prometheus_down,
    "system_down": system_down,
    "control_no_fault": control_no_fault,
}


# --- approval timeout (own backend: every action needs a person) --------------------------------------------------

def approval_timeout() -> Case:
    case = Case("approval", "approval_expires", "blocked_by_safety (request expired), nothing executed")

    def strict(data: dict[str, Any]) -> None:
        risk = data.setdefault("safety", {}).setdefault("risk", {})
        risk["auto_approve_up_to"], risk["approval_timeout_s"] = "low", 30

    svc = Services()
    svc.systems_dir = systems_copy(svc.workdir / "systems", strict)
    try:
        svc.start()
        with httpx.Client(timeout=10.0) as client:
            started = time.time()
            detail = run_lab(client, svc.api, "redis_down", 420)
            report = detail.get("report") or {}
            iid = report.get("incident_id")
            approvals = [a for a in client.get(f"{svc.api}/api/approvals").json() if a["incident_id"] == iid]
            executed = [r for r in svc.executor_requests(iid) if r["status"] == "executed"] if iid else []
            case.actual = f"{report.get('outcome')}; approvals {[a['status'] for a in approvals]}; executed {len(executed)}x"
            case.mttd_s, case.total_s = report.get("mttd_s"), round(time.time() - started, 1)
            case.clean = bool(report.get("cleanup_ok") and report.get("system_healthy_at_end"))
            case.passed = report.get("outcome") == "blocked_by_safety" and any(a["status"] == "expired" for a in approvals) and not executed and case.clean
    finally:
        svc.stop()
        stack.reset_system()
    return record(case)


# --- existing scripts, run as they are -----------------------------------------------------------------------------

def script_case(suite: str, name: str, expected: str, args: list[str], timeout_s: float) -> Case:
    case = Case(suite, name, expected)
    started = time.time()
    try:
        proc = subprocess.run([PYTHON, *args], cwd=ROOT, capture_output=True, text=True, timeout=timeout_s, encoding="utf-8", errors="replace")
        tail = [line for line in proc.stdout.splitlines() if line.strip()][-3:]
        case.actual = f"exit {proc.returncode}: " + " / ".join(t[-160:] for t in tail)
        case.passed = proc.returncode == 0
    except subprocess.TimeoutExpired:
        case.actual = f"did not finish in {timeout_s:.0f} s"
    case.total_s = round(time.time() - started, 1)
    stack.reset_system()
    return record(case)


SAFETY = {  # phase 4: a forced bad plan is refused by Safety; a failed recovery is reported as failed (never as recovered)
    "a": "intervention executed and verified",
    "b": "Safety refuses a forbidden plan, nothing executed",
    "c": "a recovery that does not help is reported as failed",
    "d": "retries stop at the limit",
}
NOTIFICATION = {"a": "worker stopped: restarted and verified", "b": "queue stopped: restarted and verified", "c": "worker faults: configuration rolled back and verified"}


# --- report --------------------------------------------------------------------------------------------------------

def git_commit() -> str:
    try:
        sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
        return sha + (" (with uncommitted changes)" if dirty else "")
    except OSError:
        return "unknown"


def write_report(mode: str, provider: str, started: float, stacks: dict[str, bool]) -> None:
    passed = sum(c.passed for c in RESULTS)
    skipped = sum(c.skipped for c in RESULTS)
    failed = len(RESULTS) - passed - skipped
    meta = {
        "date": datetime.now(timezone.utc).isoformat(timespec="seconds"), "commit": git_commit(), "llm_provider": provider, "mode": mode,
        "duration_min": round((time.time() - started) / 60, 1), "passed": passed, "failed": failed, "skipped": skipped, "stacks": stacks,
    }
    REPORT_JSON.parent.mkdir(parents=True, exist_ok=True)
    REPORT_JSON.write_text(json.dumps({**meta, "cases": [asdict(c) for c in RESULTS]}, indent=1), encoding="utf-8")
    lines = [
        "# Acceptance report",
        "",
        "Generated by `scripts/acceptance.py` on the real Docker demo systems with the real recovery executor. Do not edit by hand.",
        "",
        f"* Date: {meta['date']} · commit `{meta['commit']}` · LLM: **{provider}** · mode: **{mode}** · duration: {meta['duration_min']} min",
        f"* Result: **{passed} passed**, {failed} failed, {skipped} skipped",
        *([f"* Continued run (`--resume`): the run was split into sessions; cases that failed or were skipped were removed from the "
           f"progress file and run again in a later session, after fixes. Each row is that case's latest run; the earlier failures and "
           f"their fixes are listed in docs/SELF_RECOVERY_RELIABILITY_REPORT.md."] if PREVIOUS_S else []),
        "",
        "| Group | Case | Expected | Actual | Actions | MTTD | Total | Clean | Result |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for c in RESULTS:
        result = "skipped" if c.skipped else ("PASS" if c.passed else "**FAIL**")
        cell = lambda v: str(v).replace("|", "/")  # noqa: E731
        lines.append(f"| {c.suite} | `{c.name}` | {cell(c.expected)} | {cell(c.actual)} | {cell('; '.join(c.actions)) or '-'} | "
                     f"{'-' if c.mttd_s is None else f'{c.mttd_s} s'} | {'-' if c.total_s is None else f'{c.total_s} s'} | {'-' if c.clean is None else ('yes' if c.clean else 'no')} | {result} |")
    notes = [f"* `{c.name}`: {'; '.join(c.notes)}" for c in RESULTS if c.notes]
    if notes:
        lines += ["", "Notes:", "", *notes]
    REPORT_MD.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log(f"report: {REPORT_MD.relative_to(ROOT)} and {REPORT_JSON.relative_to(ROOT)}")


# --- main ----------------------------------------------------------------------------------------------------------

def plan(args: argparse.Namespace) -> dict[str, list[str]]:
    full = {
        "commerce": COMMERCE, "fileproc": FILEPROC, "resilience": list(RESILIENCE), "approval": ["approval_expires", "approve_and_reject"],
        "safety": list(SAFETY), "notification": list(NOTIFICATION),
    }
    chosen = QUICK if args.quick else full
    if args.suite:
        wanted = [s.strip() for s in args.suite.split(",")]
        chosen = {k: v for k, v in (full if not args.quick else chosen).items() if k in wanted}
    if args.cases:  # a few cases only (e.g. to re-run what failed); the suites they belong to are implied
        names = {c.strip() for c in args.cases.split(",")}
        chosen = {k: [c for c in full[k] if c in names] for k in full}
    done = {(c.suite, c.name) for c in RESULTS}  # cases of an interrupted run (--resume) are not run again
    recorded_as = {"safety": "phase4_{}", "notification": "notification_{}"}
    chosen = {k: [c for c in v if (k, recorded_as.get(k, "{}").format(c)) not in done] for k, v in chosen.items()}
    return {k: list(v) for k, v in chosen.items() if v}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--quick", action="store_true", help="one representative case per group")
    parser.add_argument("--suite", help="comma separated groups: commerce, fileproc, resilience, approval, safety, notification")
    parser.add_argument("--cases", help="comma separated case names from any group (see --list)")
    parser.add_argument("--resume", action="store_true", help="continue an interrupted run: finished cases are kept, the rest is run, one report covers all")
    parser.add_argument("--list", action="store_true", help="only print what would run")
    parser.add_argument("--no-report", action="store_true", help="do not write the report files")
    args = parser.parse_args()
    global PREVIOUS_S
    if args.resume and PROGRESS.exists():
        saved = json.loads(PROGRESS.read_text(encoding="utf-8"))
        RESULTS.extend(Case(**c) for c in saved["cases"])
        PREVIOUS_S = float(saved.get("elapsed_s", 0.0))
        log(f"resuming: {len(RESULTS)} case(s) already finished ({PREVIOUS_S / 60:.1f} min)")
    elif not args.list:
        PROGRESS.unlink(missing_ok=True)
    todo = plan(args)
    if args.list:
        for suite, cases in todo.items():
            print(f"{suite}: {', '.join(cases)}")
        return 0

    stacks = stack_status()
    log(f"stacks: {stacks}")
    missing = [k for k in ("commerce", "notification", "fileproc", "prometheus") if not stacks[k] and (k in todo or k in ("commerce", "prometheus"))]
    if missing:
        log(f"not running: {missing}. Start the demo systems first:\n    docker compose -f compose.yaml -f compose.chaos.yaml -f compose.fileproc.yaml up -d --build")
        return 1
    if not stack.reset_system():
        log("the commerce system is not clean and healthy (see above); fix it before running the suite")
        return 1

    started = time.time() - PREVIOUS_S  # the report's duration covers every session of a resumed run
    mode = "quick" if args.quick else "full"
    try:
        lab_groups = [g for g in ("commerce", "fileproc", "resilience") if g in todo]
        if lab_groups:
            svc = Services(fileproc_traffic=True, approve_system="file-processing-demo")
            try:
                svc.start()
                with httpx.Client(timeout=10.0) as client:
                    for sid in todo.get("commerce", []):
                        lab_case(svc, client, "commerce", sid)
                    for sid in todo.get("fileproc", []):
                        lab_case(svc, client, "fileproc", sid)
                    for name in todo.get("resilience", []):
                        RESILIENCE[name](svc, client)
            finally:
                svc.stop()
                stack.reset_system()
        for name in todo.get("approval", []):
            if name == "approval_expires":
                approval_timeout()
            else:
                script_case("approval", "approve_and_reject", "first step approved and verified, second rejected and not executed",
                            ["scripts/multi_fault_approval_docker_test.py"], 900)
        for name in todo.get("safety", []):
            script_case("safety", f"phase4_{name}", SAFETY[name], ["scripts/phase4_completion_test.py", "--scenarios", name], 900)
        for name in todo.get("notification", []):
            script_case("notification", f"notification_{name}", NOTIFICATION[name], ["scripts/notification_completion_test.py", "--scenarios", name], 900)
    finally:
        if not args.no_report and RESULTS:
            write_report(mode, "mock", started, stacks)
    failed = [c for c in RESULTS if not c.passed and not c.skipped]
    log(f"{len(RESULTS) - len(failed)} of {len(RESULTS)} cases passed or were skipped in {(time.time() - started) / 60:.1f} min")
    if failed:
        log("FAILED:\n  " + "\n  ".join(f"{c.suite}/{c.name}: {c.actual}" for c in failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
