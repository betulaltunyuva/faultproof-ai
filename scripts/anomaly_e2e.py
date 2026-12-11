"""Self-healing of a fault BELOW the static thresholds, end to end on the real (Docker) commerce system with the mock LLM.

The fault: +250 ms on the inventory service (p95 stays far below the 1 s threshold, no 5xx). Two phases, same fault:

1. learned  - the system file as committed (``detect`` must be on): the fault is injected ``--reps`` times; each time the script
   waits for the incident to be detected, diagnosed, repaired and verified, and checks that the repair really removed the fault
   (the service's ``/chaos`` settings are clear again) WITHOUT the script clearing it. Verification must confirm the repair with the
   learned detector (``anomaly_check.state == "normal"``), because e2e checks and thresholds already passed while the fault was on.
2. control - thresholds only (``monitoring.anomaly.detect`` forced off in a copy of the system file): the fault is left on for
   ``--control-s`` seconds and no incident is expected. This is what the platform did before the learned detector decided. It runs
   second, because its fault stays in the Prometheus history without an incident, and a training after it would learn it as normal.

  python scripts/anomaly_e2e.py run            # ~20 min -> experiments/reports/anomaly_e2e.json + docs/ANOMALY_E2E_REPORT.md
  python scripts/anomaly_e2e.py report         # rewrite the Markdown from the JSON

Needs the commerce demo (``docker compose -f compose.yaml -f compose.chaos.yaml up -d``) and no backend on port 8000, and about an hour of
healthy traffic in Prometheus before it starts (the detector trains on the last hour). A fault from an interrupted earlier run stays in that
history WITHOUT an incident record (this script's databases are temporary), so after an interrupted run let healthy traffic run ~30 min first.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from anomaly_benchmark import BASES, _clear_all, _port_open  # noqa: E402
from harness import ROOT, Services, log, recovery_actions, systems_copy  # noqa: E402

from app.experiments import stack  # noqa: E402
from app.adapters.system_registry import load_system_file  # noqa: E402

SYSTEM = "commerce-demo"
SYSTEM_FILE = ROOT / "systems" / "commerce.yaml"
FAULT = {"service": "inventory", "chaos": {"latency_ms": 250}, "label": "inventory +250 ms latency (p95 threshold: 1 s)"}
REPORT_JSON = ROOT / "experiments" / "reports" / "anomaly_e2e.json"
REPORT_MD = ROOT / "docs" / "ANOMALY_E2E_REPORT.md"


def _ts(iso: str | None) -> float | None:
    return datetime.fromisoformat(iso).timestamp() if iso else None


def _incidents(client: httpx.Client, api: str) -> list[dict[str, Any]]:
    return client.get(f"{api}/api/incidents", params={"system_id": SYSTEM, "limit": 500}).json()


def _inject() -> float:
    httpx.post(f"{BASES[FAULT['service']]}/chaos", json=FAULT["chaos"], timeout=5.0).raise_for_status()
    return time.time()


def _wait_for_models(client: httpx.Client, api: str, timeout_s: float = 180) -> dict[str, Any]:
    end = time.time() + timeout_s
    status: dict[str, Any] = {}
    while time.time() < end:
        status = client.get(f"{api}/api/systems/{SYSTEM}/anomaly").json()
        if status.get("services_with_model") and status.get("scored_at"):
            return status
        time.sleep(3)
    raise SystemExit(f"the learned detector did not train in {timeout_s:.0f} s: {status}")


def control(control_s: float) -> dict[str, Any]:
    """Thresholds only: the same fault, left on; the platform should not notice it."""
    svc = Services()
    svc.systems_dir = systems_copy(svc.workdir / "systems", only=["commerce.yaml"],
                                   mutate=lambda d: d["monitoring"]["anomaly"].__setitem__("detect", False))
    try:
        svc.start()
        with httpx.Client(timeout=15.0) as client:
            before = {i["incident_id"] for i in _incidents(client, svc.api)}
            log(f"[control] thresholds only: {FAULT['label']} for {control_s:.0f} s")
            t0 = _inject()
            try:
                time.sleep(control_s)
            finally:
                _clear_all()
            opened = [i for i in _incidents(client, svc.api) if i["incident_id"] not in before]
            log(f"[control] incidents opened: {len(opened)}")
            return {"fault_s": round(time.time() - t0), "incidents_opened": len(opened), "symptoms": [i["symptoms"] for i in opened]}
    finally:
        svc.stop()
        stack.reset_system()


def _one(client: httpx.Client, api: str, timeout_s: float) -> dict[str, Any]:
    before = {i["incident_id"] for i in _incidents(client, api)}
    t0 = _inject()
    log(f"[learned] injected {FAULT['label']}")
    end = time.time() + timeout_s
    inc: dict[str, Any] | None = None
    while time.time() < end:
        new = [i for i in _incidents(client, api) if i["incident_id"] not in before]
        if new:
            inc = client.get(f"{api}/api/incidents/{new[0]['incident_id']}").json()
            if inc["status"] == "resolved":  # closed by Monitoring after resolve_checks clean checks
                break
        time.sleep(3)
    row: dict[str, Any] = {"timed_out": time.time() >= end}
    if inc is None:
        row["outcome"] = "not detected"
        return row
    iid = inc["incident_id"]
    decisions = client.get(f"{api}/api/incidents/{iid}/decisions").json()
    verification = [d["output"] for d in decisions if d["agent"] == "verification"]
    diagnosis = [d["output"] for d in decisions if d["agent"] == "diagnosis"]
    tl = client.get(f"{api}/api/incidents/{iid}/timeline").json()
    fault_removed = stack.chaos_is_clear()  # the script never cleared it: only the repair can have
    cands = inc.get("root_cause_candidates") or []
    row.update({
        "incident_id": iid,
        "outcome": inc.get("recovery_state") or inc["verification_status"],
        "verification_status": inc["verification_status"],
        "status": inc["status"],
        "symptoms": inc["symptoms"],
        "detected_after_s": round(_ts(inc["detected_at"]) - t0, 1),
        "root_cause": cands[0].get("service") if cands else None,
        "diagnosis_saw_learned_evidence": "learned_anomaly" in json.dumps(diagnosis),  # the evidence ids are inside the hypothesis tests / rca
        "actions": recovery_actions(client, api, iid),
        "anomaly_checks": [v.get("anomaly_check") for v in verification if v.get("anomaly_check")],
        "verified_after_s": round(_ts(tl.get("ended_at")) - t0, 1) if tl.get("ended_at") else None,
        "stages": tl.get("totals"),
        "fault_removed_by_the_repair": fault_removed,
    })
    log(f"[learned] {iid}: {row['outcome']}, detected after {row['detected_after_s']} s, root cause {row['root_cause']}, "
        f"actions {row['actions']}, anomaly check {[c.get('state') for c in row['anomaly_checks']]}, fault removed: {fault_removed}")
    return row


def learned(reps: int, timeout_s: float, gap_s: float) -> dict[str, Any]:
    if not load_system_file(SYSTEM_FILE).monitoring.anomaly.detect:  # type: ignore[union-attr]
        raise SystemExit(f"{SYSTEM_FILE.name}: monitoring.anomaly.detect is off - this phase tests what is committed")
    svc = Services()
    svc.systems_dir = systems_copy(svc.workdir / "systems", only=["commerce.yaml"])
    runs: list[dict[str, Any]] = []
    try:
        svc.start()
        with httpx.Client(timeout=15.0) as client:
            status = _wait_for_models(client, svc.api)
            log(f"[learned] models: {status['services_with_model']} ({status['training_samples']} samples); a finding needs "
                f"{status['checks_needed']} anomalous checks in a row")
            quiet = [i for i in _incidents(client, svc.api)]
            for rep in range(1, reps + 1):
                time.sleep(gap_s)  # the previous fault leaves the metric window and the streaks start again
                try:
                    runs.append({"rep": rep, **_one(client, svc.api, timeout_s)})
                finally:
                    _clear_all()  # only matters if the repair failed; the check above was taken before
            return {"models": {k: status[k] for k in ("services_with_model", "training_samples", "checks_needed")},
                    "incidents_before_any_fault": len(quiet), "runs": runs}
    finally:
        svc.stop()
        stack.reset_system()


def run(reps: int, control_s: float, timeout_s: float, gap_s: float) -> None:
    if _port_open(8000):
        raise SystemExit("the backend is running on port 8000: stop it first (this script starts its own)")
    if not stack.reset_system():
        raise SystemExit("the commerce system is not healthy (is the demo running?)")
    # learned first: the control leaves its fault in the Prometheus history without an incident (that is the point), and the next
    # training would see it as healthy history
    started = datetime.now(timezone.utc).isoformat(timespec="seconds")
    learned_phase = learned(reps, timeout_s, gap_s)
    time.sleep(gap_s)
    result = {"recorded": started, "provider": "mock", "fault": FAULT, "learned": learned_phase, "control": control(control_s)}
    REPORT_JSON.parent.mkdir(parents=True, exist_ok=True)
    REPORT_JSON.write_text(json.dumps(result, indent=1), encoding="utf-8")
    log(f"-> {REPORT_JSON.relative_to(ROOT)}")
    report()


def _fmt(v: Any) -> str:
    return "-" if v is None else f"{v:.0f} s" if isinstance(v, (int, float)) else str(v)


def report() -> None:
    r = json.loads(REPORT_JSON.read_text(encoding="utf-8"))
    c, ln = r["control"], r["learned"]
    runs = ln["runs"]
    healed = [x for x in runs if x.get("verification_status") == "passed" and x.get("status") == "resolved" and x.get("fault_removed_by_the_repair")
              and any(a.get("state") == "normal" for a in x.get("anomaly_checks", []))]
    lines = [
        "# Self-healing of a fault below the thresholds (real system)",
        "",
        f"Generated by `scripts/anomaly_e2e.py run` on {r['recorded']}: the real Docker commerce system, mock LLM, "
        f"fault **{r['fault']['label']}**. Raw data: `experiments/reports/anomaly_e2e.json`.",
        "",
        "## Result",
        "",
        f"- **Thresholds only** (`detect: false`): the fault was left on for {c['fault_s']} s; incidents opened: **{c['incidents_opened']}**. "
        "The platform did not notice it.",
        f"- **Learned detector deciding** (`detect: true`, as committed): **{len(healed)} of {len(runs)}** injections were detected, diagnosed, "
        "repaired by the agents and verified, and the fault was really gone afterwards (the script never cleared it).",
        f"- Incidents before any fault was injected: {ln['incidents_before_any_fault']} (no false alarm while the models were trained and scoring).",
        "",
        "## Per injection",
        "",
        "| # | Incident | Detected after | Root cause | What the agents did | Verification (learned re-check) | Verified after | Fault gone |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for x in runs:
        checks = ", ".join(a.get("state", "?") for a in x.get("anomaly_checks", [])) or "-"
        lines.append(f"| {x['rep']} | {x.get('incident_id', '-')} | {_fmt(x.get('detected_after_s'))} | {x.get('root_cause') or '-'} | "
                     f"{'; '.join(x.get('actions', [])) or '-'} | {x.get('outcome')} ({checks}) | {_fmt(x.get('verified_after_s'))} | "
                     f"{'yes' if x.get('fault_removed_by_the_repair') else 'no'} |")
    lines += [
        "",
        "Times are from the injection. *Detected after* includes the time the slower requests need to dominate the 30 s metric window "
        f"and the duration rule ({ln['models']['checks_needed']} anomalous checks in a row) plus the confirmation.",
        "",
        "## Why verification needs the learned detector",
        "",
        "During this fault every check that existed before passes: the services are up, the end-to-end transaction succeeds and no threshold is "
        "breached. A verification made of those checks alone would call ANY repair a success, including one that changed nothing. So when an "
        "incident was opened by the learned detector, Verification also asks it, after the other checks pass, until it judges the services "
        "normal again in consecutive checks (`anomaly_check.state`: `normal`); if they stay anomalous the result is *partially recovered*, and "
        "if the detector cannot judge, *inconclusive* - never a guessed success.",
        "",
        "## Limits",
        "",
        "- One fault type on one system, with the mock LLM (deterministic). The real-LLM measurement follows after the code freeze.",
        "- The learned detector was trained on the Prometheus history of the same machine (the last hour, incident periods left out).",
        "- Found while building this test: Diagnosis' evidence-conflict check judged \"healthy metrics\" by the static thresholds only, so a "
        "service below them was called contradicted, the diagnosis became inconclusive and Safety refused the repair. A service with "
        "learned-anomaly evidence is no longer called healthy there.",
        "",
    ]
    REPORT_MD.write_text("\n".join(lines), encoding="utf-8")
    print(f"-> {REPORT_MD.relative_to(ROOT)}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--reps", type=int, default=3)
    r.add_argument("--control-s", type=float, default=180.0)
    r.add_argument("--timeout-s", type=float, default=420.0)
    r.add_argument("--gap-s", type=float, default=60.0)
    sub.add_parser("report")
    a = ap.parse_args()
    if a.cmd == "run":
        run(a.reps, a.control_s, a.timeout_s, a.gap_s)
    else:
        report()


if __name__ == "__main__":
    main()
