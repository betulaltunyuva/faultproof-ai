"""Calibration of the hand-set root-cause weights (``backend/app/agents/hypothesis_validator.py``) against KNOWN root causes.

The weights of the hypothesis validator were set by hand. This script checks them with data instead of argument:

    collect   runs Chaos Lab scenarios (known ground truth) on the real Docker demo systems with the real executor and the mock LLM.
              The backend writes the exact inputs of every final ranking (evidence, read-only test results, affected services,
              structural origins, the model's confidences) to a folder (FAULTPROOF_EVIDENCE_DUMP); each record is labelled with the
              scenario's true root cause(s).
    evaluate  replays the ranking OFFLINE with any weights on that labelled set and writes a report:
              1. accuracy of the hand-set weights (top-1, all true causes in the top k, mean reciprocal rank, margin);
              2. sensitivity: every weight is drawn at random within +-50 % of its value (many draws): how often does the answer change?
              3. one weight at a time set to 0 and doubled: which weights matter at all on this data?
              4. learned weights: a ranking model (softmax over the candidates of each incident, linear in the same features the hand-set
                 rules use) fitted on the data and judged by leave-one-scenario-out cross-validation against the hand-set weights.

The weights are only ever changed by a person after reading the report; this script changes no code.

    backend\\.venv\\Scripts\\python.exe scripts\\rca_calibration.py collect --reps 1
    backend\\.venv\\Scripts\\python.exe scripts\\rca_calibration.py collect --reps 1 --resume   # after an interruption
    backend\\.venv\\Scripts\\python.exe scripts\\rca_calibration.py evaluate
"""
from __future__ import annotations

import argparse
import json
import math
import random
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT / "scripts"))

DATA = ROOT / "experiments" / "datasets" / "rca_calibration"
REPORT_MD = ROOT / "docs" / "RCA_CALIBRATION_REPORT.md"
REPORT_JSON = ROOT / "experiments" / "reports" / "rca_calibration.json"
GAP_S = 45  # old errors must leave the metric window before the next scenario (as in the acceptance suite)

# the weights the replay may change: module constants of the hypothesis validator (support W_*, contradiction C_*, the LLM share)
WEIGHT_NAMES = [
    "W_ORIGIN", "W_DEPENDENCY_DOWN", "W_OWN_ERROR", "CAP_OWN_ERROR", "W_CALLER_LOG", "CAP_CALLER_LOG", "W_LATENCY", "W_TRACE",
    "W_TRACE_PEER", "W_MEMORY", "W_ASYNC", "W_PROBE_FAILED", "W_DEPLOY", "C_DEPLOY_AFTER_ONSET", "W_RESOURCE", "W_OOM",
    "VICTIM_DISCOUNT_WITH_OWN_SIGNAL", "W_FEEDBACK_OK", "C_FEEDBACK_FAILED", "CAP_FEEDBACK_FAILED", "C_VICTIM_EXPLICIT", "C_VICTIM",
    "C_PROBE_HEALTHY", "C_UNAFFECTED", "LLM_WEIGHT",
]


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


# --- collect -------------------------------------------------------------------------------------------------------

def collect(args: argparse.Namespace) -> int:
    import httpx

    from acceptance import COMMERCE, FILEPROC
    from app.experiments import stack
    from harness import Services, run_lab

    if not stack.reset_system():
        log("the commerce system is not clean and healthy; start the demo stacks first")
        return 1
    run_dir = DATA / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dumps = run_dir / "dumps"
    labels: list[dict[str, Any]] = []
    wanted = [s for s in COMMERCE + FILEPROC if not args.scenarios or s in args.scenarios.split(",")]
    done: set[tuple[str, int]] = set()
    if args.resume:  # an interrupted collection: scenarios already labelled (in any earlier folder) are not run again
        for old in DATA.glob("*/labels.json"):
            done |= {(lab["scenario"], lab["rep"]) for lab in json.loads(old.read_text(encoding="utf-8"))}
        log(f"resuming: {len(done)} labelled incident(s) already collected")
    svc = Services(fileproc_traffic=True, approve_system="file-processing-demo", extra_env={"FAULTPROOF_EVIDENCE_DUMP": str(dumps)})
    try:
        svc.start()
        with httpx.Client(timeout=10.0) as client:
            catalog = {s["id"]: s for s in client.get(f"{svc.api}/api/chaos/scenarios").json()}
            for rep in range(1, args.reps + 1):
                for sid in wanted:
                    if (sid, rep) in done:
                        continue
                    info = catalog.get(sid)
                    if info is None or not info["available"]:
                        log(f"skip {sid}: {info['unavailable_reason'] if info else 'unknown scenario'}")
                        continue
                    detail = run_lab(client, svc.api, sid, 480)
                    report = detail.get("report") or {}
                    labels.append({
                        "scenario": sid, "rep": rep, "incident_id": report.get("incident_id"),
                        "root_causes": report.get("root_causes") or info.get("root_causes") or [], "outcome": report.get("outcome"),
                    })
                    run_dir.mkdir(parents=True, exist_ok=True)
                    (run_dir / "labels.json").write_text(json.dumps(labels, indent=1), encoding="utf-8")  # after every scenario: an interruption loses nothing
                    log(f"{sid} (rep {rep}): incident {report.get('incident_id')}, outcome {report.get('outcome')}, true cause {labels[-1]['root_causes']}")
                    time.sleep(GAP_S)
    finally:
        svc.stop()
        stack.reset_system()
    log(f"collected {len(labels)} labelled incident(s) in {run_dir.relative_to(ROOT)}")
    return 0


# --- the labelled set ----------------------------------------------------------------------------------------------

@dataclass
class Case:
    scenario: str
    system_id: str
    truth: list[str]
    doc: dict[str, Any]  # the dump of the FIRST validation of the incident (the diagnosis that chose the first repair)


def load_cases() -> list[Case]:
    cases: list[Case] = []
    for run_dir in sorted(p for p in DATA.glob("*") if (p / "labels.json").exists()):
        for lab in json.loads((run_dir / "labels.json").read_text(encoding="utf-8")):
            dump = run_dir / "dumps" / f"{lab['incident_id']}-1.json"
            if not lab.get("incident_id") or not dump.exists() or not lab.get("root_causes"):
                continue  # no incident (a no-fault control) or no diagnosis was run: nothing to rank
            doc = json.loads(dump.read_text(encoding="utf-8"))
            cases.append(Case(lab["scenario"], doc["system_id"], list(lab["root_causes"]), doc))
    return cases


# --- offline replay ------------------------------------------------------------------------------------------------

class Replay:
    """Re-computes the validator's final ranking of a recorded case with any weights (module constants are swapped for the call)."""

    def __init__(self) -> None:
        import app.agents.hypothesis_validator as hv
        from app.adapters.system_registry import SystemRegistry
        from app.schemas.analysis import Evidence, ProbeResult

        self.hv = hv
        self.base = {n: float(getattr(hv, n)) for n in WEIGHT_NAMES}
        self.systems = SystemRegistry.from_directory(ROOT / "systems")
        self.Evidence, self.ProbeResult = Evidence, ProbeResult
        self._validators: dict[str, Any] = {}

    def validator(self, system_id: str) -> Any:
        if system_id not in self._validators:
            self._validators[system_id] = self.hv.HypothesisValidator(self.systems.get(system_id), None)  # type: ignore[arg-type]
        return self._validators[system_id]

    def scores(self, case: Case, weights: dict[str, float] | None = None) -> list[tuple[str, float]]:
        d = case.doc
        evidence = [self.Evidence.model_validate(e) for e in d["evidence"]]
        tests = [self.ProbeResult.model_validate(t) for t in d["tests"]]
        saved = {n: getattr(self.hv, n) for n in WEIGHT_NAMES}
        try:
            for n, v in (weights or {}).items():
                setattr(self.hv, n, v)
            ranked = self.validator(d["system_id"])._rank(d["names"], d["llm_conf"], evidence, tests, set(d["affected"]), set(d["origins"]))
        finally:
            for n, v in saved.items():
                setattr(self.hv, n, v)
        return [(s.service, s.final) for s in ranked]


def metrics(rankings: list[tuple[Case, list[tuple[str, float]]]]) -> dict[str, float]:
    top1 = topk = rr = 0.0
    found = total = 0
    margins: list[float] = []
    for case, ranked in rankings:
        order = [s for s, _ in ranked]
        k = len(case.truth)
        top1 += order[0] in case.truth if order else 0
        found += sum(1 for t in case.truth if t in order)
        total += len(case.truth)
        topk += set(case.truth) <= set(order[:k])
        first_true = next((i for i, s in enumerate(order) if s in case.truth), None)
        rr += 0 if first_true is None else 1 / (first_true + 1)
        best_true = max((v for s, v in ranked if s in case.truth), default=0.0)
        best_false = max((v for s, v in ranked if s not in case.truth), default=0.0)
        margins.append(best_true - best_false)
    n = max(1, len(rankings))
    return {"cases": len(rankings), "top1": top1 / n, "all_true_in_top_k": topk / n, "mrr": rr / n, "true_among_candidates": found / max(1, total),
            "median_margin": sorted(margins)[len(margins) // 2] if margins else 0.0, "min_margin": min(margins) if margins else 0.0}


# --- learned weights: softmax ranking over the candidates of each incident -----------------------------------------

def features(replay: Replay, case: Case) -> dict[str, list[float]]:
    """The contribution of each weight to each candidate's score, by finite differences of the hand-set ranking (the score is linear in
    every W/C below its caps; the clamp to [0, 1] and the caps make it piecewise linear, which the differences capture locally)."""
    base = dict(replay.scores(case))
    feats: dict[str, list[float]] = {s: [] for s in base}
    for n in WEIGHT_NAMES:
        if n in ("LLM_WEIGHT",) or n.startswith("CAP_") or n == "VICTIM_DISCOUNT_WITH_OWN_SIGNAL":
            continue
        bumped = dict(replay.scores(case, {n: replay.base[n] + 0.01}))
        for s in feats:
            feats[s].append((bumped.get(s, base[s]) - base[s]) / 0.01)
    llm = case.doc["llm_conf"]
    for s in feats:
        feats[s].append(float(llm.get(s) or 0.0))
    return feats


def learned_feature_names() -> list[str]:
    return [n for n in WEIGHT_NAMES if not (n == "LLM_WEIGHT" or n.startswith("CAP_") or n == "VICTIM_DISCOUNT_WITH_OWN_SIGNAL")] + ["llm_confidence"]


def fit(data: list[tuple[dict[str, list[float]], list[str]]], dim: int, l2: float = 1.0, steps: int = 600, lr: float = 0.3) -> list[float]:
    """Gradient descent on the softmax (conditional logit) loss: each incident's true cause(s) should outrank the other candidates."""
    w = [0.0] * dim
    for _ in range(steps):
        grad = [l2 * x / max(1, len(data)) for x in w]
        for feats, truth in data:
            names = list(feats)
            logits = [sum(a * b for a, b in zip(w, feats[s])) for s in names]
            top = max(logits)
            exp = [math.exp(v - top) for v in logits]
            z = sum(exp)
            probs = [e / z for e in exp]
            target = [1 / len(truth) if s in truth else 0.0 for s in names]
            for j in range(dim):
                grad[j] += sum((p - t) * feats[s][j] for p, t, s in zip(probs, target, names)) / len(data)
        w = [a - lr * g for a, g in zip(w, grad)]
    return w


def learned_ranking(w: list[float], feats: dict[str, list[float]]) -> list[tuple[str, float]]:
    return sorted(((s, sum(a * b for a, b in zip(w, f))) for s, f in feats.items()), key=lambda x: -x[1])


# --- evaluate ------------------------------------------------------------------------------------------------------

def evaluate(args: argparse.Namespace) -> int:
    cases = load_cases()
    if not cases:
        log(f"no labelled cases under {DATA.relative_to(ROOT)}: run 'collect' first")
        return 1
    replay = Replay()
    rng = random.Random(args.seed)

    hand = [(c, replay.scores(c)) for c in cases]
    hand_m = metrics(hand)
    recorded_ok = sum(1 for c, r in hand if [s for s, _ in r] == [x["service"] for x in c.doc["ranking"]])
    log(f"hand-set weights: {hand_m}; replay reproduces the live ranking in {recorded_ok}/{len(cases)} case(s)")

    # 2. random perturbation of all weights at once
    draws = []
    wrong_in = [0] * len(cases)  # per incident: in how many draws the leading hypothesis is not a true cause
    hand_right = [bool(r) and r[0][0] in c.truth for c, r in hand]
    margins_right: list[float] = []  # per draw: the smallest margin over the incidents the hand-set weights get right
    for _ in range(args.draws):
        weights = {n: v * rng.uniform(1 - args.spread, 1 + args.spread) for n, v in replay.base.items()}
        ranked = [(c, replay.scores(c, weights)) for c in cases]
        m = metrics(ranked)
        draws.append(m)
        for i, (c, r) in enumerate(ranked):
            wrong_in[i] += not (r and r[0][0] in c.truth)
        margins_right.append(min((metrics([x])["min_margin"] for x, ok in zip(ranked, hand_right) if ok), default=0.0))
    margins_right.sort()
    fragile = [{"scenario": c.scenario, "truth": c.truth, "wrong_share": wrong_in[i] / args.draws, "hand_set_right": hand_right[i],
                "hand_set_margin": round(metrics([hand[i]])["min_margin"], 3)} for i, c in enumerate(cases) if wrong_in[i]]
    top1s = sorted(d["top1"] for d in draws)
    same = sum(1 for d in draws if d["top1"] == hand_m["top1"]) / len(draws)
    min_margins = sorted(d["min_margin"] for d in draws)

    # 3. one weight at a time: off and doubled
    single: list[dict[str, Any]] = []
    for n in WEIGHT_NAMES:
        off = metrics([(c, replay.scores(c, {n: 0.0})) for c in cases])
        dbl = metrics([(c, replay.scores(c, {n: replay.base[n] * 2})) for c in cases])
        single.append({"weight": n, "value": replay.base[n], "top1_off": off["top1"], "top1_doubled": dbl["top1"],
                       "mrr_off": off["mrr"], "mrr_doubled": dbl["mrr"], "min_margin_off": round(off["min_margin"], 3), "min_margin_doubled": round(dbl["min_margin"], 3)})

    # 4. learned weights, leave-one-scenario-out
    feats = {id(c): features(replay, c) for c in cases}
    scenarios = sorted({c.scenario for c in cases})
    dim = len(learned_feature_names())
    cv_learned: list[tuple[Case, list[tuple[str, float]]]] = []
    cv_hand: list[tuple[Case, list[tuple[str, float]]]] = []
    for held in scenarios:
        train = [(feats[id(c)], c.truth) for c in cases if c.scenario != held]
        w = fit(train, dim)
        for c in cases:
            if c.scenario == held:
                cv_learned.append((c, learned_ranking(w, feats[id(c)])))
                cv_hand.append((c, replay.scores(c)))
    learned_m, cv_hand_m = metrics(cv_learned), metrics(cv_hand)
    w_all = fit([(feats[id(c)], c.truth) for c in cases], dim)

    misses = [{"scenario": c.scenario, "truth": c.truth, "ranking": [(s, round(v, 3)) for s, v in r[:4]]} for c, r in hand if not r or r[0][0] not in c.truth]
    result = {
        "date": datetime.now(timezone.utc).isoformat(timespec="seconds"), "cases": len(cases), "scenarios": scenarios,
        "replay_reproduces_live": recorded_ok, "hand_set": hand_m, "misses": misses,
        "perturbation": {"draws": args.draws, "spread": args.spread, "top1_same_as_hand_set": same,
                         "top1_min": top1s[0], "top1_p05": top1s[int(0.05 * len(top1s))], "top1_median": top1s[len(top1s) // 2], "top1_max": top1s[-1],
                         "min_margin_lowest": min_margins[0], "min_margin_p05": min_margins[int(0.05 * len(min_margins))], "min_margin_median": min_margins[len(min_margins) // 2],
                         "draws_with_every_true_cause_ahead": sum(1 for m in min_margins if m > 0) / len(min_margins),
                         "hand_right_cases": sum(hand_right), "draws_keeping_every_hand_right_case": sum(1 for m in margins_right if m > 0) / len(margins_right),
                         "hand_right_min_margin_median": margins_right[len(margins_right) // 2], "hand_right_min_margin_p05": margins_right[int(0.05 * len(margins_right))],
                         "fragile": fragile},
        "single_weights": single,
        "learned_cv": {"learned": learned_m, "hand_set_same_folds": cv_hand_m, "weights_on_all_data": dict(zip(learned_feature_names(), [round(x, 3) for x in w_all]))},
    }
    REPORT_JSON.parent.mkdir(parents=True, exist_ok=True)
    REPORT_JSON.write_text(json.dumps(result, indent=1), encoding="utf-8")
    write_markdown(result, replay.base)
    log(f"report: {REPORT_MD.relative_to(ROOT)} and {REPORT_JSON.relative_to(ROOT)}")
    return 0


def pct(x: float) -> str:
    return f"{100 * x:.0f} %"


def write_markdown(r: dict[str, Any], base: dict[str, float]) -> None:
    h, p, cv = r["hand_set"], r["perturbation"], r["learned_cv"]
    matter = [s for s in r["single_weights"] if s["top1_off"] < h["top1"] or s["top1_doubled"] < h["top1"]]
    same_margin = lambda v: abs(v - round(h["min_margin"], 3)) < 1e-9  # noqa: E731
    idle = [s["weight"] for s in r["single_weights"] if s["top1_off"] == h["top1"] and s["top1_doubled"] == h["top1"] and s["mrr_off"] == h["mrr"]
            and s["mrr_doubled"] == h["mrr"] and same_margin(s["min_margin_off"]) and same_margin(s["min_margin_doubled"])]
    idle_txt = ", ".join("`" + w + "`" for w in idle) or "none"
    matter_txt = ", ".join("`" + x["weight"] + "`" for x in matter) or "none"
    lines = [
        "# Root-cause weights: calibration against known root causes",
        "",
        "Generated by `scripts/rca_calibration.py evaluate`. Do not edit by hand.",
        "",
        f"* Date: {r['date']} · {r['cases']} labelled incidents from {len(r['scenarios'])} Chaos Lab scenarios (real Docker, real executor, mock LLM)",
        f"* The offline replay reproduces the ranking the live system computed in {r['replay_reproduces_live']} of {r['cases']} incidents.",
        "* What is measured: the hypothesis validator's FINAL ranking of each incident's first diagnosis (evidence + read-only tests), "
        "against the scenario's ground truth. Top-1 is correct when the leading hypothesis is a true cause. In a multi-fault incident the "
        "validator ranks the hypotheses of ONE diagnosis; the other fault is separated by Monitoring's per-fault analysis (measured by the "
        "acceptance suite), so a second true cause that is not even a candidate here is expected, not a ranking error.",
        "* Margin = score of the best true cause minus the best wrong candidate (> 0: a true cause leads). The smallest margin over all "
        "incidents says how close the closest call was.",
        "",
        "## 1. Hand-set weights",
        "",
        "| Top-1 correct | Mean reciprocal rank | Median margin | Smallest margin | True causes that are candidates at all |",
        "|---|---|---|---|---|",
        f"| {pct(h['top1'])} | {h['mrr']:.3f} | {h['median_margin']:.3f} | {h['min_margin']:.3f} | {pct(h['true_among_candidates'])} |",
        "",
    ]
    if r["misses"]:
        lines += ["Incidents where the top hypothesis is not a true cause:", ""]
        lines += [f"* `{m['scenario']}`: true {m['truth']}, ranking {m['ranking']}" for m in r["misses"]]
        lines.append("")
    lines += [
        f"## 2. Sensitivity: all weights at random within +-{int(100 * p['spread'])} % ({p['draws']} draws)",
        "",
        f"Top-1 accuracy equals the hand-set result in **{pct(p['top1_same_as_hand_set'])}** of the draws "
        f"(min {pct(p['top1_min'])}, 5th percentile {pct(p['top1_p05'])}, median {pct(p['top1_median'])}, max {pct(p['top1_max'])}). "
        f"On the {p['hand_right_cases']} incidents the hand-set weights get right, every one stays right in "
        f"**{pct(p['draws_keeping_every_hand_right_case'])}** of the draws; their smallest margin is {p['hand_right_min_margin_median']:.3f} in the "
        f"median draw and {p['hand_right_min_margin_p05']:.3f} in the 5th percentile.",
        "",
        "Incidents whose answer changes in some draws:",
        "",
        "| Scenario | True cause | Right with hand-set weights | Hand-set margin | Wrong in share of draws |",
        "|---|---|---|---|---|",
        *[f"| `{f['scenario']}` | {', '.join(f['truth'])} | {'yes' if f['hand_set_right'] else 'no'} | {f['hand_set_margin']:.3f} | {pct(f['wrong_share'])} |" for f in p["fragile"]],
        "",
        "## 3. One weight at a time (set to 0, doubled)",
        "",
        "| Weight | Value | Top-1 when 0 | Top-1 when doubled | Smallest margin when 0 | Smallest margin when doubled |",
        "|---|---|---|---|---|---|",
    ]
    for s in r["single_weights"]:
        if s["weight"] in idle:
            continue
        lines.append(f"| `{s['weight']}` | {s['value']:g} | {pct(s['top1_off'])} | {pct(s['top1_doubled'])} | {s['min_margin_off']:.3f} | {s['min_margin_doubled']:.3f} |")
    lines += [
        "",
        f"Weights that changed nothing on this data (neither top-1 nor the smallest margin, at 0 or doubled): {idle_txt}. "
        "They are not shown to be useless: the scenarios simply contain no evidence they act on.",
        f"Weights whose removal or doubling lowers top-1 accuracy: {matter_txt}.",
        "",
        "## 4. Learned weights (leave-one-scenario-out cross-validation)",
        "",
        "A ranking model linear in the same features (softmax over each incident's candidates, L2-regularised) is fitted on all scenarios "
        "but one and scored on the held-out scenario; every scenario is held out once. The hand-set weights are scored on the same folds.",
        "",
        "| Weights | Top-1 correct | MRR |",
        "|---|---|---|",
        f"| hand-set | {pct(cv['hand_set_same_folds']['top1'])} | {cv['hand_set_same_folds']['mrr']:.3f} |",
        f"| learned (held-out) | {pct(cv['learned']['top1'])} | {cv['learned']['mrr']:.3f} |",
        "",
        "## Limits",
        "",
        "* The evidence comes from three small demo systems and the mock LLM; the read-only tests the validator chose were recorded once "
        "(with other weights it might have chosen other tests). A real deployment needs its own labelled incidents.",
        "* The ground truth is the injected fault; a scenario can make another service fail too (a cascade): only the injected cause counts.",
        "* Few incidents per scenario: differences of one or two incidents are not significant.",
        "",
    ]
    REPORT_MD.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect", help="run labelled Chaos Lab scenarios on Docker and record the validator's inputs")
    c.add_argument("--reps", type=int, default=1)
    c.add_argument("--scenarios", help="comma separated scenario ids (default: every commerce and file-processing scenario)")
    c.add_argument("--resume", action="store_true", help="skip the scenarios already collected (continue an interrupted collection)")
    e = sub.add_parser("evaluate", help="replay the ranking offline and write the calibration report")
    e.add_argument("--draws", type=int, default=500)
    e.add_argument("--spread", type=float, default=0.5)
    e.add_argument("--seed", type=int, default=7)
    args = parser.parse_args()
    return collect(args) if args.cmd == "collect" else evaluate(args)


if __name__ == "__main__":
    sys.exit(main())
