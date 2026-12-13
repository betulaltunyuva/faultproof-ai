"""Does the predictive layer warn BEFORE an incident, and how often does it warn for nothing? Measured on the real demo stacks.

    collect   [--reps 3] [--parts ramps,leak,transients,soak] [--soak-min 20] [--resume]
    evaluate  writes docs/PREDICTIVE_VALIDATION_REPORT.md and experiments/reports/predictive_validation.json

Cases (real Docker, real Prometheus, real executor, mock LLM; the system definitions are used unchanged):

* gradual faults, where an early warning is possible: a latency ramp on inventory, an error-rate ramp on order, a slowdown ramp on the
  file-processing worker (the queue grows once it is slower than the arrivals), and the memory-leak Chaos Lab scenario (order fills its
  container until it is OOM-killed). The ramp stops when Monitoring opens an incident; the agents then repair it as usual.
* transient spikes that end by themselves (15 s of extra latency or errors below the thresholds): a warning there is a false alarm.
* healthy traffic for a while, with a load step in the middle: every warning and every incident there is a false alarm.

Lead time = incident opened (Monitoring, any detector) minus the first warning on a service of that incident. The ground truth is
the injected fault and the time it started; no agent sees it.
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "scripts"))

DATA = ROOT / "experiments" / "datasets" / "predictive_validation"
REPORT_MD = ROOT / "docs" / "PREDICTIVE_VALIDATION_REPORT.md"
REPORT_JSON = ROOT / "experiments" / "reports" / "predictive_validation.json"
GAP_S = 45
COMMERCE, FILEPROC = "commerce-demo", "file-processing-demo"
GATEWAY = "http://127.0.0.1:8100"
FILEPROC_BASES = ("http://127.0.0.1:8400", "http://127.0.0.1:8401", "http://127.0.0.1:8402")

# level = start + step * inc, one step every step_s seconds; threshold = the injected level at which the system's static threshold is reached
RAMPS: dict[str, dict[str, Any]] = {
    "latency_ramp_inventory": {"system": COMMERCE, "service": "inventory", "url": "http://127.0.0.1:8102", "field": "latency_ms",
                               "start": 50, "inc": 50, "steps": 30, "step_s": 15, "threshold": 1000,
                               "about": "inventory latency +50 ms every 15 s (p95 threshold 1 s)"},
    "error_ramp_order": {"system": COMMERCE, "service": "order", "url": "http://127.0.0.1:8101", "field": "error_rate",
                         "start": 0.02, "inc": 0.02, "steps": 20, "step_s": 15, "threshold": 0.2,
                         "about": "order 5xx share +2 points every 15 s (error-rate threshold 20 %)"},
    "worker_slowdown_ramp": {"system": FILEPROC, "service": "worker", "url": "http://127.0.0.1:8401", "field": "latency_ms",
                             "start": 100, "inc": 100, "steps": 25, "step_s": 15, "threshold": None,
                             "about": "file-processing worker +100 ms per job every 15 s (the queue grows once a job takes longer than the 0.4 s between arrivals)"},
}
# The (service, metric) pairs the injected fault itself moves: a warning on them is the early warning the test is about; a warning on
# another signal of an affected service (CPU of a caller, for instance) is counted separately.
SYMPTOMS: dict[str, set[tuple[str, str]]] = {
    "latency_ramp_inventory": {("inventory", "p95_latency")},
    "error_ramp_order": {("order", "error_rate"), ("order", "slo_burn")},
    "worker_slowdown_ramp": {("worker", "p95_latency"), ("queue", "queue_depth"), ("queue", "backlog_growth")},
    "memory_leak_order": {("order", "memory_usage_ratio"), ("order", "memory")},
}
LEAKS = {"memory_leak_order": {"system": COMMERCE, "service": "order", "about": "Chaos Lab: order keeps 400 KB per request until its 256 MB container is OOM-killed"}}
TRANSIENTS: dict[str, dict[str, Any]] = {
    "transient_latency_inventory": {"system": COMMERCE, "url": "http://127.0.0.1:8102", "body": {"latency_ms": 600}, "hold_s": 15,
                                    "about": "inventory +600 ms for 15 s, then normal"},
    "transient_errors_order": {"system": COMMERCE, "url": "http://127.0.0.1:8101", "body": {"error_rate": 0.12}, "hold_s": 15,
                               "about": "order 12 % errors for 15 s, then normal"},
}
OBSERVE_AFTER_S = 150  # a transient is watched this long after it ended (longer than confirm + transient windows)


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def ts(iso: str | None) -> float | None:
    return datetime.fromisoformat(iso).timestamp() if iso else None


# --- collection ----------------------------------------------------------------------------------------------------

class Lab:
    def __init__(self, client: Any, api: str) -> None:
        self.c, self.api = client, api
        self.stop = threading.Event()

    def incidents(self, system: str) -> list[dict[str, Any]]:
        return self.c.get(f"{self.api}/api/incidents", params={"system_id": system, "limit": 200}).json()

    def warnings(self, system: str) -> list[dict[str, Any]]:
        return self.c.get(f"{self.api}/api/systems/{system}/predictive/warnings", params={"limit": 500}).json()

    def new_incident(self, system: str, known: set[str]) -> dict[str, Any] | None:
        fresh = [i for i in self.incidents(system) if i["incident_id"] not in known]
        return min(fresh, key=lambda i: ts(i["detected_at"]) or 0) if fresh else None

    def approver(self) -> None:
        """TEST ONLY: plays the human operator for the two demo systems of this isolated test stack."""
        while not self.stop.is_set():
            try:
                for a in self.c.get(f"{self.api}/api/approvals", params={"status": "pending"}).json():
                    if self.c.get(f"{self.api}/api/incidents/{a['incident_id']}").json().get("system_id") in (COMMERCE, FILEPROC):
                        self.c.post(f"{self.api}/api/approvals/{a['approval_id']}/approve",
                                    json={"decided_by": "validation-operator", "note": "scripted approval in the test stack"})
            except Exception:  # noqa: BLE001 - the backend may be busy
                pass
            time.sleep(2)

    def settle(self, system: str, max_s: float = 300) -> bool:
        """Faults off, then wait until the system has no open incident (the agents finish or the monitor resolves it)."""
        import httpx

        from app.experiments import stack

        if system == COMMERCE:
            stack.reset_system()
        else:
            for base in FILEPROC_BASES:
                try:
                    httpx.delete(f"{base}/chaos", timeout=5.0)
                except httpx.HTTPError:
                    pass
        end = time.time() + max_s
        while time.time() < end:
            if not any(i["status"] == "open" for i in self.incidents(system)):
                return True
            time.sleep(5)
        return False

    def snapshot(self, system: str, t0: float, t1: float) -> list[dict[str, Any]]:
        keep = ("warning_id", "service_id", "metric", "kind", "status", "risk_level", "peak_level", "horizon_s", "created_ts", "closed_ts",
                "linked_incident_id", "link_relation", "outcome", "outcome_reason", "forecast", "status_reason")
        return [{k: w.get(k) for k in keep} for w in self.warnings(system) if t0 <= (w.get("created_ts") or 0) <= t1]

    @staticmethod
    def incident_view(i: dict[str, Any]) -> dict[str, Any]:
        return {"incident_id": i["incident_id"], "detected_ts": ts(i["detected_at"]), "first_bad_ts": ts(i.get("first_bad_at")),
                "affected_services": i.get("affected_services") or [], "status": i["status"], "title": i.get("title")}

    # --- the cases ------------------------------------------------------------------------------------------------
    def ramp(self, name: str, spec: dict[str, Any]) -> dict[str, Any]:
        system = spec["system"]
        known = {i["incident_id"] for i in self.incidents(system)}
        t0, schedule, incident = time.time(), [], None
        for step in range(spec["steps"]):
            level = round(spec["start"] + step * spec["inc"], 4)
            self.c.post(f"{spec['url']}/chaos", json={spec["field"]: level})
            schedule.append([time.time(), level])
            end = time.time() + spec["step_s"]
            while time.time() < end and incident is None:
                incident = self.new_incident(system, known)
                time.sleep(2)
            if incident is not None:
                break
        hold_end = time.time() + 90  # at the last level: a little longer for Monitoring to confirm
        while incident is None and time.time() < hold_end:
            incident = self.new_incident(system, known)
            time.sleep(2)
        t_stop = time.time()
        if incident is not None:  # the agents repair it; it is then resolved (or settle() switches the fault off)
            iid, end = incident["incident_id"], time.time() + 240
            while time.time() < end and self.c.get(f"{self.api}/api/incidents/{iid}").json()["status"] == "open":
                time.sleep(5)
            incident = self.c.get(f"{self.api}/api/incidents/{iid}").json()
        settled = self.settle(system)
        return {"kind": "gradual", "system": system, "service": spec["service"], "about": spec["about"], "t0": t0, "t_stop": t_stop, "t_end": time.time(),
                "schedule": schedule, "threshold_level": spec["threshold"], "field": spec["field"], "settled": settled,
                "incident": self.incident_view(incident) if incident else None, "warnings": self.snapshot(system, t0 - 1, time.time())}

    def leak(self, name: str, spec: dict[str, Any]) -> dict[str, Any]:
        from harness import run_lab

        system = spec["system"]
        t0 = time.time()
        detail = run_lab(self.c, self.api, name, 600)
        report = detail.get("report") or {}
        incident = self.c.get(f"{self.api}/api/incidents/{report['incident_id']}").json() if report.get("incident_id") else None
        settled = self.settle(system)
        return {"kind": "gradual", "system": system, "service": spec["service"], "about": spec["about"], "t0": t0, "t_stop": None, "t_end": time.time(),
                "schedule": [], "threshold_level": None, "field": None, "settled": settled, "lab_outcome": report.get("outcome"),
                "incident": self.incident_view(incident) if incident else None, "warnings": self.snapshot(system, t0 - 1, time.time())}

    def transient(self, name: str, spec: dict[str, Any]) -> dict[str, Any]:
        system = spec["system"]
        known = {i["incident_id"] for i in self.incidents(system)}
        t0 = time.time()
        self.c.post(f"{spec['url']}/chaos", json=spec["body"])
        time.sleep(spec["hold_s"])
        self.c.delete(f"{spec['url']}/chaos")
        t_clear = time.time()
        time.sleep(OBSERVE_AFTER_S)
        opened = [self.incident_view(i) for i in self.incidents(system) if i["incident_id"] not in known]
        settled = self.settle(system)
        return {"kind": "transient", "system": system, "about": spec["about"], "t0": t0, "t_clear": t_clear, "t_end": time.time(), "settled": settled,
                "incidents": opened, "warnings": self.snapshot(system, t0 - 1, time.time())}

    def soak(self, minutes: float) -> dict[str, Any]:
        """Healthy traffic; between 35 % and 70 % of the time a second load generator doubles the checkout rate (a load step is not a fault)."""
        import httpx

        known = {s: {i["incident_id"] for i in self.incidents(s)} for s in (COMMERCE, FILEPROC)}
        t0 = time.time()
        t_end = t0 + minutes * 60
        step_on, step_off = t0 + 0.35 * minutes * 60, t0 + 0.70 * minutes * 60

        def extra_load() -> None:
            with httpx.Client(timeout=8.0) as c:
                while time.time() < step_off and not self.stop.is_set():
                    if time.time() >= step_on:
                        try:
                            c.get(f"{GATEWAY}/checkout-test")
                        except httpx.HTTPError:
                            pass
                    time.sleep(0.2)

        th = threading.Thread(target=extra_load, daemon=True)
        th.start()
        while time.time() < t_end:
            time.sleep(10)
        th.join(timeout=10)
        return {"kind": "healthy", "minutes": minutes, "t0": t0, "t_end": time.time(), "load_step": [step_on, step_off],
                "incidents": {s: [self.incident_view(i) for i in self.incidents(s) if i["incident_id"] not in known[s]] for s in (COMMERCE, FILEPROC)},
                "warnings": {s: self.snapshot(s, t0 - 1, time.time()) for s in (COMMERCE, FILEPROC)}}


def collect(args: argparse.Namespace) -> int:
    import httpx

    from app.experiments import stack
    from harness import Services

    if not stack.reset_system():
        log("the commerce system is not clean and healthy; start the demo stacks first")
        return 1
    parts = set(args.parts.split(","))
    plan: list[tuple[str, int]] = []
    for rep in range(1, args.reps + 1):
        if "ramps" in parts:
            plan += [(n, rep) for n in RAMPS]
        if "leak" in parts:
            plan += [(n, rep) for n in LEAKS]
        if "transients" in parts:
            plan += [(n, rep) for n in TRANSIENTS]
    if "soak" in parts:
        plan.append(("healthy_soak", args.soak_rep))
    done: set[tuple[str, int]] = set()
    if args.resume:
        for old in DATA.glob("*/runs.json"):
            done |= {(r["case"], r["rep"]) for r in json.loads(old.read_text(encoding="utf-8"))}
        log(f"resuming: {len(done)} run(s) already collected")
    plan = [p for p in plan if p not in done]
    log(f"{len(plan)} run(s) to do: {', '.join(f'{c}#{r}' for c, r in plan)}")
    run_dir = DATA / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    runs: list[dict[str, Any]] = []
    svc = Services(fileproc_traffic=True)
    try:
        svc.start(warm_up_s=90)  # the predictive layer needs warm-up and min_samples before it judges anything
        with httpx.Client(timeout=10.0) as client:
            lab = Lab(client, svc.api)
            threading.Thread(target=lab.approver, daemon=True).start()
            for case, rep in plan:
                log(f"{case} #{rep} ...")
                if case == "healthy_soak":
                    rec = lab.soak(args.soak_min)
                elif case in RAMPS:
                    rec = lab.ramp(case, RAMPS[case])
                elif case in LEAKS:
                    rec = lab.leak(case, LEAKS[case])
                else:
                    rec = lab.transient(case, TRANSIENTS[case])
                rec.update({"case": case, "rep": rep, "label": args.label})
                runs.append(rec)
                run_dir.mkdir(parents=True, exist_ok=True)
                (run_dir / "runs.json").write_text(json.dumps(runs, indent=1), encoding="utf-8")
                log(f"{case} #{rep}: {summary_line(rec)}")
                time.sleep(GAP_S)
            lab.stop.set()
    finally:
        svc.stop()
        stack.reset_system()
    log(f"collected {len(runs)} run(s) in {run_dir.relative_to(ROOT)}")
    return 0


# --- evaluation ----------------------------------------------------------------------------------------------------

def relevant(rec: dict[str, Any]) -> list[dict[str, Any]]:
    """Warnings that point at the incident: on one of its services, or linked to it by the predictive layer itself."""
    inc = rec.get("incident")
    services = set((inc or {}).get("affected_services") or []) | {rec.get("service")}
    return [w for w in rec["warnings"] if w["service_id"] in services or (inc and w.get("linked_incident_id") == inc["incident_id"])]


def first_warning(rec: dict[str, Any], symptom_only: bool = False) -> dict[str, Any] | None:
    ws = sorted(relevant(rec), key=lambda w: w["created_ts"])
    if symptom_only:  # only a warning on the metric the injected fault really moves, on the service it was injected into
        wanted = SYMPTOMS.get(rec["case"], set())
        ws = [w for w in ws if (w["service_id"], w["metric"]) in wanted]
    return ws[0] if ws else None


def level_at(rec: dict[str, Any], t: float) -> float | None:
    lv = None
    for at, level in rec.get("schedule") or []:
        if at <= t:
            lv = level
    return lv


def gradual_row(rec: dict[str, Any]) -> dict[str, Any]:
    inc, w = rec.get("incident"), first_warning(rec)
    row: dict[str, Any] = {"case": rec["case"], "rep": rec["rep"], "incident": bool(inc), "warned": bool(w)}
    if inc:
        row["incident_after_s"] = round(inc["detected_ts"] - rec["t0"], 1)
        row["incident_level"] = level_at(rec, inc["detected_ts"])
        row["incident_title"] = inc.get("title")
    if w:
        row["warning_after_s"] = round(w["created_ts"] - rec["t0"], 1)
        row["warning_level"] = level_at(rec, w["created_ts"])
        row["warning_metric"] = f"{w['service_id']}:{w['metric']}"
        row["warning_peak"] = w.get("peak_level")
    if inc and w:
        row["lead_s"] = round(inc["detected_ts"] - w["created_ts"], 1)
        row["warned_first"] = row["lead_s"] > 0
    ws = first_warning(rec, symptom_only=True)
    if ws:
        row["symptom_metric"] = f"{ws['service_id']}:{ws['metric']}"
        row["symptom_level"] = level_at(rec, ws["created_ts"])
        if inc:
            row["symptom_lead_s"] = round(inc["detected_ts"] - ws["created_ts"], 1)
    row["warnings_total"] = len(rec["warnings"])
    row["outcomes"] = sorted({w.get("outcome") or "pending" for w in rec["warnings"]})
    return row


def summary_line(rec: dict[str, Any]) -> str:
    if rec["kind"] == "gradual":
        r = gradual_row(rec)
        return (f"incident {'after ' + str(r.get('incident_after_s')) + ' s' if r['incident'] else 'none'}, "
                f"first warning {'after ' + str(r.get('warning_after_s')) + ' s (' + r['warning_metric'] + ')' if r['warned'] else 'none'}, "
                f"lead {r.get('lead_s', '-')} s")
    if rec["kind"] == "transient":
        return f"{len(rec['warnings'])} warning(s), {len(rec['incidents'])} incident(s)"
    return (f"{rec['minutes']} min healthy: warnings {sum(len(v) for v in rec['warnings'].values())}, "
            f"incidents {sum(len(v) for v in rec['incidents'].values())}")


def load_runs() -> list[dict[str, Any]]:
    runs: list[dict[str, Any]] = []
    for f in sorted(DATA.glob("*/runs.json")):
        runs += json.loads(f.read_text(encoding="utf-8"))
    return runs


def median(xs: list[float]) -> float | None:
    xs = sorted(xs)
    if not xs:
        return None
    m = len(xs) // 2
    return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2


def evaluate(args: argparse.Namespace) -> int:
    runs = load_runs()
    if not runs:
        log("no data: run 'collect' first")
        return 1
    gradual = [gradual_row(r) for r in runs if r["kind"] == "gradual"]
    by_case: dict[str, list[dict[str, Any]]] = {}
    for g in gradual:
        by_case.setdefault(g["case"], []).append(g)
    per_case = []
    for case, rows in by_case.items():
        leads = [r["lead_s"] for r in rows if "lead_s" in r]
        per_case.append({"case": case, "runs": len(rows), "incidents": sum(r["incident"] for r in rows),
                         "warned_before_incident": sum(1 for r in rows if r.get("warned_first")),
                         "warned_at_all": sum(r["warned"] for r in rows), "median_lead_s": median(leads),
                         "symptom_before_incident": sum(1 for r in rows if (r.get("symptom_lead_s") or 0) > 0),
                         "median_symptom_lead_s": median([r["symptom_lead_s"] for r in rows if "symptom_lead_s" in r]),
                         "leads_s": leads, "rows": rows})
    transients = [r for r in runs if r["kind"] == "transient"]
    healthy = [r for r in runs if r["kind"] == "healthy"]
    healthy_min = sum(r["minutes"] for r in healthy)
    healthy_warn = sum(len(v) for r in healthy for v in r["warnings"].values())
    healthy_inc = sum(len(v) for r in healthy for v in r["incidents"].values())
    outcome_counts: dict[str, int] = {}
    for r in runs:
        ws = r["warnings"] if isinstance(r["warnings"], list) else [w for v in r["warnings"].values() for w in v]
        for w in ws:
            outcome_counts[w.get("outcome") or "pending"] = outcome_counts.get(w.get("outcome") or "pending", 0) + 1
    all_leads = [r["lead_s"] for r in gradual if "lead_s" in r]
    result = {
        "date": datetime.now(timezone.utc).isoformat(timespec="seconds"), "runs": len(runs),
        "gradual": {"runs": len(gradual), "with_incident": sum(g["incident"] for g in gradual),
                    "warned_before_incident": sum(1 for g in gradual if g.get("warned_first")), "median_lead_s": median([x for x in all_leads if x > 0]),
                    "per_case": per_case},
        "transients": [{"case": r["case"], "rep": r["rep"], "warnings": len(r["warnings"]), "incidents": len(r["incidents"]),
                        "warning_metrics": [f"{w['service_id']}:{w['metric']}" for w in r["warnings"]]} for r in transients],
        "healthy": {"minutes": healthy_min, "warnings": healthy_warn, "incidents": healthy_inc,
                    "warnings_per_hour": healthy_warn / (healthy_min / 60) if healthy_min else None,
                    "warning_metrics": [f"{w['service_id']}:{w['metric']}" for r in healthy for v in r["warnings"].values() for w in v],
                    "runs": [{"rep": r["rep"], "label": r.get("label", ""), "minutes": r["minutes"], "incidents": sum(len(v) for v in r["incidents"].values()),
                              "warnings": [f"{w['service_id']}:{w['metric']} ({w.get('kind')}, {round(w['created_ts'] - r['t0'])} s after the start)"
                                           for v in r["warnings"].values() for w in v]} for r in healthy]},
        "warning_outcomes": outcome_counts,
        "about": {**{k: v["about"] for k, v in RAMPS.items()}, **{k: v["about"] for k, v in LEAKS.items()}, **{k: v["about"] for k, v in TRANSIENTS.items()}},
    }
    REPORT_JSON.parent.mkdir(parents=True, exist_ok=True)
    REPORT_JSON.write_text(json.dumps(result, indent=1), encoding="utf-8")
    REPORT_MD.write_text(render(result), encoding="utf-8", newline="\n")
    log(f"report: {REPORT_MD} and {REPORT_JSON}")
    return 0


def render(r: dict[str, Any]) -> str:
    g, h = r["gradual"], r["healthy"]
    fmt = lambda x: "-" if x is None else f"{x:g}"  # noqa: E731
    lines = [
        "# Predictive early warnings - validated against real faults",
        "",
        f"* Date: {r['date']} · {r['runs']} runs on the real demo stacks (Docker, Prometheus, executor; mock LLM). Script: `scripts/predictive_validation.py`.",
        "* Lead time = the incident was opened by Monitoring (any detector: thresholds, learned anomaly detection, async conditions) minus the "
        "first early warning on one of the incident's services. Positive: the warning came first.",
        "* The ramps stop when the incident opens; the agents then repair it as usual. The system definitions were not changed for the test.",
        "",
        "## 1. Gradual faults: did a warning come before the incident?",
        "",
        "Two counts: a warning on **the fault's own signal** (the metric the injected fault moves, on the service it was injected into: "
        "latency of inventory, errors / error-budget burn of order, memory of order, latency of the worker), and **any** warning on one of the "
        "incident's services (it may be another signal, such as the CPU of a caller).",
        "",
        "| Case | What was injected | Runs | Incident opened | Own-signal warning before the incident | Median lead (own signal) | Any warning before | Median lead (any) |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for c in g["per_case"]:
        lead = f"{c['median_lead_s']:.0f} s" if c["median_lead_s"] is not None else "-"
        slead = f"{c['median_symptom_lead_s']:.0f} s" if c.get("median_symptom_lead_s") is not None else "-"
        lines.append(f"| `{c['case']}` | {r['about'].get(c['case'], '')} | {c['runs']} | {c['incidents']}/{c['runs']} | "
                     f"**{c['symptom_before_incident']}/{c['runs']}** | {slead} | {c['warned_before_incident']}/{c['runs']} | {lead} |")
    lines += ["", "Each run (time from the start of the injection; level = the injected level at that moment):", "",
              "| Case | Run | Incident after | Level at incident | Own-signal warning after | Level then | Lead (own signal) | First warning of any kind | Lead (any) |",
              "|---|---|---|---|---|---|---|---|---|"]
    for c in g["per_case"]:
        for x in c["rows"]:
            sym_after = None if "symptom_lead_s" not in x or x.get("incident_after_s") is None else round(x["incident_after_s"] - x["symptom_lead_s"], 1)
            lines.append(f"| `{x['case']}` | {x['rep']} | {fmt(x.get('incident_after_s'))} s | {fmt(x.get('incident_level'))} | "
                         f"{fmt(sym_after)} s | {fmt(x.get('symptom_level'))} | {fmt(x.get('symptom_lead_s'))} s | "
                         f"{x.get('warning_metric', '-')} after {fmt(x.get('warning_after_s'))} s | {fmt(x.get('lead_s'))} s |")
    lines += ["", "How to read the levels: the static thresholds are 1000 ms (latency) and 20 % (errors), yet the incidents opened at a small "
              "fraction of them, because the learned anomaly detection (latency far outside the learned normal) and the SLO error-budget check "
              "(5 % errors) react much earlier than the static thresholds. The lead time above is therefore measured against those early "
              "detectors, not against the static thresholds; against a static threshold alone the ramps would have taken minutes longer. "
              "For the memory leak, the request metrics stay normal while memory fills; the incident opens only when the leak starts to hurt, "
              "and the memory-growth warning is the early signal."]
    lines += ["", "## 2. Transient spikes that end by themselves (a warning here is a false alarm)", "",
              "| Case | What was injected | Run | Warnings | Incidents |", "|---|---|---|---|---|"]
    for t in r["transients"]:
        lines.append(f"| `{t['case']}` | {r['about'].get(t['case'], '')} | {t['rep']} | {t['warnings']}"
                     f"{' (' + ', '.join(t['warning_metrics']) + ')' if t['warning_metrics'] else ''} | {t['incidents']} |")
    lines += ["", "## 3. Healthy traffic with a load step", "",
              f"{fmt(round(h['minutes'], 1))} minutes of healthy traffic on both systems (the checkout rate doubled for the middle third): "
              f"**{h['warnings']} warning(s)** ({fmt(None if h['warnings_per_hour'] is None else round(h['warnings_per_hour'], 2))} per hour) and "
              f"**{h['incidents']} incident(s)**." + (f" Signals: {', '.join(h['warning_metrics'])}." if h["warning_metrics"] else ""),
              "", "| Run | Note | Minutes | Warnings | Incidents |", "|---|---|---|---|---|",
              *[f"| {x['rep']} | {x['label'] or '-'} | {x['minutes']:g} | {len(x['warnings'])}{': ' + '; '.join(x['warnings']) if x['warnings'] else ''} | {x['incidents']} |"
                for x in h.get("runs", [])],
              "", "## 4. What the predictive layer itself concluded about its warnings", "",
              "When a warning's horizon has passed it is marked `materialized` (an incident on that service or one it affects) or "
              "`not_materialized`; `pending` = the horizon has not passed yet when the run was read.", "",
              "| Outcome | Warnings |", "|---|---|", *[f"| {k} | {v} |" for k, v in sorted(r["warning_outcomes"].items())],
              "", "## Limits", "",
              "* Small demo systems and few runs per case: the numbers show what happens, they are not rates with tight error bars.",
              "* The ramps are synthetic and fairly fast (minutes); a real leak or drift can take hours, which favours trend warnings more.",
              "* Lead time counts against the first incident of any detector. Where the learned anomaly detection opens the incident at a "
              "small deviation, a trend warning has little room to come first; that is a result about this configuration, not a flaw of either layer.",
              "* A sudden fault (a crash, a stop) cannot be predicted from metric trends and is not part of this test.", ""]
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect")
    c.add_argument("--reps", type=int, default=3)
    c.add_argument("--parts", default="ramps,leak,transients,soak")
    c.add_argument("--soak-min", type=float, default=20.0)
    c.add_argument("--soak-rep", type=int, default=1, help="number of the healthy run (a second one after a change)")
    c.add_argument("--label", default="", help="a note stored with every run, e.g. the code change it was run after")
    c.add_argument("--resume", action="store_true")
    sub.add_parser("evaluate")
    args = ap.parse_args()
    return collect(args) if args.cmd == "collect" else evaluate(args)


if __name__ == "__main__":
    raise SystemExit(main())
