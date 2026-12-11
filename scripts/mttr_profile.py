"""Where does the recovery time go? Runs Chaos Lab scenarios on the real (Docker) commerce system with the mock LLM and records,
for every run, the time from fault injection to verified recovery (MTTR) split into stages (``GET /api/incidents/{id}/timeline``).

  python scripts/mttr_profile.py run --label before        # ~35 min -> experiments/reports/mttr_before.json
  python scripts/mttr_profile.py run --label after
  python scripts/mttr_profile.py compare before after --notes experiments/reports/mttr_changes.md   # -> docs/MTTR_REPORT.md

Needs the commerce demo (``docker compose -f compose.yaml -f compose.chaos.yaml up -d``) and no backend on port 8000 (this script starts
its own backend and recovery executor, with fresh databases, monitoring only the commerce system).
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import ROOT, Services, log, recovery_actions, run_lab, systems_copy  # noqa: E402

from app.experiments import stack  # noqa: E402
from app.timeline import STAGES  # noqa: E402

REPORTS = ROOT / "experiments" / "reports"
REPORT_MD = ROOT / "docs" / "MTTR_REPORT.md"
SCENARIOS = ["redis_down", "inventory_error_injection", "inventory_latency_injection", "order_error_injection", "bad_deploy_order", "pool_exhaustion_inventory"]
GAP_S = 20  # quiet time between two runs (old errors leave the metric window)


def _ts(iso: str | None) -> float | None:
    return datetime.fromisoformat(iso).timestamp() if iso else None


def run(label: str, reps: int, scenarios: list[str]) -> Path:
    svc = Services()
    svc.systems_dir = systems_copy(svc.workdir / "systems", only=["commerce.yaml"])
    runs: list[dict[str, Any]] = []
    try:
        svc.start()
        with httpx.Client(timeout=15.0) as client:
            for rep in range(1, reps + 1):
                for sid in scenarios:
                    log(f"[{label}] {sid} #{rep}")
                    detail = run_lab(client, svc.api, sid, 480)
                    report = detail.get("report") or {}
                    iid = report.get("incident_id")
                    row: dict[str, Any] = {"scenario": sid, "rep": rep, "outcome": report.get("outcome") or detail.get("status"), "incident_id": iid,
                                           "mttd_s": report.get("mttd_s"), "timed_out": bool(detail.get("timed_out"))}
                    if iid:
                        tl = client.get(f"{svc.api}/api/incidents/{iid}/timeline").json()
                        injected = _ts(detail.get("fault_injected_at"))
                        end = _ts(tl.get("ended_at"))
                        row.update({
                            "mttr_s": round(end - injected, 1) if injected and end else None,
                            "stages": tl["totals"], "confirmation_s": tl["totals"].get("monitoring"),
                            "actions": recovery_actions(client, svc.api, iid),
                            "simulated_plans": [
                                {"plan": p.get("label"), "status": p.get("status"), "duration_s": p.get("duration_s"), "phases": p.get("phases") or {}}
                                for rep_ in client.get(f"{svc.api}/api/incidents/{iid}/simulations").json() for p in rep_.get("plans", [])
                            ],
                        })
                    runs.append(row)
                    log(f"    {row['outcome']}  MTTD {row.get('mttd_s')} s  MTTR {row.get('mttr_s')} s  {row.get('stages')}")
                    time.sleep(GAP_S)
    finally:
        svc.stop()
        stack.reset_system()
    REPORTS.mkdir(parents=True, exist_ok=True)
    out = REPORTS / f"mttr_{label}.json"
    out.write_text(json.dumps({"label": label, "recorded": datetime.now(timezone.utc).isoformat(timespec="seconds"), "provider": "mock",
                               "reps": reps, "scenarios": scenarios, "runs": runs}, indent=1), encoding="utf-8")
    log(f"-> {out.relative_to(ROOT)}")
    return out


# --- comparison ------------------------------------------------------------------------------------------------------

def _ok(r: dict[str, Any]) -> bool:
    return r.get("outcome") == "recovered" and r.get("mttr_s") is not None


def _med(xs: list[float]) -> float | None:
    return round(statistics.median(xs), 1) if xs else None


def _stage_medians(runs: list[dict[str, Any]]) -> dict[str, float]:
    keys = [s for s in ("detection", *STAGES)]
    out: dict[str, float] = {}
    for k in keys:
        vals = [r["mttd_s"] if k == "detection" else r["stages"].get(k, 0.0) for r in runs if _ok(r) and (k != "detection" or r.get("mttd_s") is not None)]
        if vals and any(vals):
            out[k] = _med(vals)  # type: ignore[assignment]
    return out


def compare(before: str, after: str, notes: str | None = None) -> None:
    b = json.loads((REPORTS / f"mttr_{before}.json").read_text(encoding="utf-8"))
    a = json.loads((REPORTS / f"mttr_{after}.json").read_text(encoding="utf-8"))
    scen = [s for s in b["scenarios"] if s in a["scenarios"]]

    def by(data: dict[str, Any], sid: str) -> list[dict[str, Any]]:
        return [r for r in data["runs"] if r["scenario"] == sid]

    lines = [
        "# Recovery time (MTTR): where it goes and what was cut",
        "",
        f"Generated by `scripts/mttr_profile.py compare {before} {after}` from `experiments/reports/mttr_{before}.json` ({b['recorded']}) and "
        f"`experiments/reports/mttr_{after}.json` ({a['recorded']}). Real Docker commerce system, real recovery executor, mock LLM, "
        f"{b['reps']} (before) / {a['reps']} (after) runs per scenario.",
        "",
        "MTTR = from fault injection to the end of the verification that confirmed the recovery. Only runs that really recovered are counted.",
        "",
        *([(ROOT / notes).read_text(encoding="utf-8").strip(), ""] if notes else []),
        "## Result",
        "",
        f"| Scenario | MTTR before (median) | MTTR after (median) | Change | Recovered before | Recovered after |",
        "|---|---|---|---|---|---|",
    ]
    allb, alla = [], []
    for sid in scen:
        rb, ra = [r["mttr_s"] for r in by(b, sid) if _ok(r)], [r["mttr_s"] for r in by(a, sid) if _ok(r)]
        allb += rb
        alla += ra
        mb, ma = _med(rb), _med(ra)
        ch = f"{(ma - mb) / mb:+.0%}" if mb and ma else "-"
        lines.append(f"| `{sid}` | {mb if mb is not None else '-'} s | {ma if ma is not None else '-'} s | {ch} | {len(rb)}/{len(by(b, sid))} | {len(ra)}/{len(by(a, sid))} |")
    mb, ma = _med(allb), _med(alla)
    if mb and ma:
        lines.append(f"| **all** | **{mb} s** | **{ma} s** | **{(ma - mb) / mb:+.0%}** | {len(allb)}/{sum(len(by(b, s)) for s in scen)} | {len(alla)}/{sum(len(by(a, s)) for s in scen)} |")
    sb, sa = _stage_medians(b["runs"]), _stage_medians(a["runs"])
    lines += ["", "## Per stage (median over all recovered runs)", "", "| Stage | Before | After | Change |", "|---|---|---|---|"]
    for k in [k for k in ("detection", *STAGES) if k in sb or k in sa]:
        x, y = sb.get(k), sa.get(k)
        ch = f"{y - x:+.1f} s" if x is not None and y is not None else "-"
        lines.append(f"| {k} | {x if x is not None else '-'} s | {y if y is not None else '-'} s | {ch} |")
    lines += ["", "*detection* = fault injection → incident opened (MTTD, measured by the Chaos Lab); *monitoring* = the confirmation part of it "
              "(first failing check → incident). The stages after detection come from the agents' own records (`GET /api/incidents/{id}/timeline`).", ""]
    multi = [(label, r) for label, data in ((before, b), (after, a)) for r in data["runs"] if len(r.get("simulated_plans") or []) > 1]
    if multi:
        lines += ["## Rounds that simulated more than one plan", "",
                  "| Run | Scenario | Plans (sandbox time each) | Sum of the plans | Simulation stage |", "|---|---|---|---|---|"]
        for label, r in multi:
            plans = r["simulated_plans"]
            each = "; ".join(f"{p['plan']} {p['status']} {p['duration_s']} s" for p in plans)
            total = round(sum(p["duration_s"] or 0 for p in plans), 1)
            lines.append(f"| {label} #{r['rep']} | `{r['scenario']}` | {each} | {total} s | {r.get('stages', {}).get('simulation', '-')} s |")
        lines += ["", "One after the other the stage is about the sum of the plans; side by side it is about the slowest plan.", ""]
    lines += ["## Every run", "", "| Run | Scenario | Outcome | MTTD | MTTR | Actions |", "|---|---|---|---|---|---|"]
    for label, data in ((before, b), (after, a)):
        for r in data["runs"]:
            lines.append(f"| {label} #{r['rep']} | `{r['scenario']}` | {r['outcome']} | {r.get('mttd_s') or '-'} s | {r.get('mttr_s') or '-'} s | {'; '.join(r.get('actions') or []) or '-'} |")
    REPORT_MD.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    log(f"-> {REPORT_MD.relative_to(ROOT)}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run")
    r.add_argument("--label", required=True)
    r.add_argument("--reps", type=int, default=2)
    r.add_argument("--scenarios", default=",".join(SCENARIOS))
    c = sub.add_parser("compare")
    c.add_argument("before")
    c.add_argument("after")
    c.add_argument("--notes", help="markdown file (repo-relative) describing what was changed between the two runs; inserted into the report")
    a = p.parse_args()
    if a.cmd == "run":
        run(a.label, a.reps, a.scenarios.split(","))
    else:
        compare(a.before, a.after, a.notes)


if __name__ == "__main__":
    main()
