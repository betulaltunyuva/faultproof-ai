"""Learned anomaly detection vs. the thresholds, on the SAME recorded metrics of the real (Docker) commerce system.

  python scripts/anomaly_benchmark.py record      # ~35 min: healthy traffic, a load change, subtle and obvious faults -> experiments/datasets/
  python scripts/anomaly_benchmark.py evaluate F  # replay a recorded dataset through both detectors -> docs/ANOMALY_DETECTION_REPORT.md
  python scripts/anomaly_benchmark.py run         # record, then evaluate

Recording needs the commerce demo running (``docker compose -f compose.yaml -f compose.chaos.yaml up -d``) and the backend NOT running
(it would detect and repair the injected faults). Evaluation is offline and deterministic: anyone can re-run it on the committed dataset.

What is compared: only the METRIC part of detection (5xx share, p95 latency, request rate from Prometheus). Health checks and dependency
signals are identical for both detectors and are left out. Both detectors run the real code (``monitoring_agent.evaluate`` and
``app.anomaly``), see every sample at the monitoring interval and need ``confirm_checks`` bad samples in a row, as in live monitoring.
"""

from __future__ import annotations

import argparse
import json
import socket
import subprocess
import sys
import time
import warnings
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from sklearn.covariance import EllipticEnvelope
from sklearn.neighbors import LocalOutlierFactor
from sklearn.svm import OneClassSVM

sys.path.insert(0, str(Path(__file__).resolve().parent))
from harness import PYTHON, ROOT, log  # noqa: E402

from app.adapters.system_registry import load_system_file  # noqa: E402
from app.agents.monitoring_agent import evaluate  # noqa: E402
from app.anomaly import AnomalyModels, Persistence, healthy_training_set, persist_checks, to_vector  # noqa: E402
from app.anomaly.detector import _transform  # noqa: E402
from app.anomaly.features import HEALTH, FEATURES, window_seconds  # noqa: E402
from app.experiments import stack  # noqa: E402
from app.schemas.system import SystemStatus  # noqa: E402
from app.tools.metrics import MetricsSnapshot, request_queries  # noqa: E402
from app.tools.prometheus import scope_promql  # noqa: E402

SYSTEM_FILE = ROOT / "systems" / "commerce.yaml"
DATASETS = ROOT / "experiments" / "datasets"
REPORT_MD = ROOT / "docs" / "ANOMALY_DETECTION_REPORT.md"
REPORT_JSON = ROOT / "experiments" / "reports" / "anomaly_benchmark.json"
BASES = {"gateway": "http://127.0.0.1:8100", "order": "http://127.0.0.1:8101", "inventory": "http://127.0.0.1:8102"}

# (label, service, chaos, kind): subtle = below the static thresholds (20 % errors, 1 s p95), obvious = above them
FAULTS = [
    ("inventory +250 ms latency", "inventory", {"latency_ms": 250}, "subtle"),
    ("order 8 % errors", "order", {"error_rate": 0.08}, "subtle"),
    ("gateway +150 ms and 5 % errors", "gateway", {"latency_ms": 150, "error_rate": 0.05}, "subtle"),
    ("inventory +1500 ms latency", "inventory", {"latency_ms": 1500}, "obvious"),
    ("order 50 % errors", "order", {"error_rate": 0.5}, "obvious"),
]


def _port_open(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _traffic(rate: float, url: str | None = None, body: dict[str, Any] | None = None) -> subprocess.Popen:
    extra = (["--url", url] if url else []) + (["--json", json.dumps(body)] if body is not None else [])
    return subprocess.Popen([PYTHON, str(ROOT / "scripts" / "traffic.py"), "--rate", str(rate), "--workers", "4", *extra], cwd=ROOT, stdout=subprocess.DEVNULL)


def _clear_all() -> None:
    for base in BASES.values():
        try:
            httpx.delete(f"{base}/chaos", timeout=3.0)
        except httpx.HTTPError:
            pass


# --- recording ----------------------------------------------------------------------------------------------------

def record(train_min: float, holdout_min: float, fault_s: float, settle_s: float) -> Path:
    if _port_open(8000):
        raise SystemExit("the backend is running on port 8000: stop it first (it would detect and repair the injected faults)")
    log("resetting the commerce system ...")
    if not stack.reset_system():
        raise SystemExit("the commerce system is not healthy (is the demo running?)")
    system = load_system_file(SYSTEM_FILE)
    segments: list[dict[str, Any]] = []
    traffic = _traffic(5)
    t0 = time.time()

    def seg(kind: str, label: str, seconds: float, **extra: Any) -> None:
        start = time.time()
        log(f"{kind}: {label} ({seconds:.0f} s)")
        time.sleep(seconds)
        segments.append({"kind": kind, "label": label, "start": start, "end": time.time(), **extra})

    try:
        seg("train", "healthy traffic (5 req/s)", train_min * 60)
        seg("healthy", "healthy traffic, held out", holdout_min * 60)
        burst = _traffic(10)
        try:
            seg("healthy", "load change: 3x traffic (15 req/s), no fault", 120, load_change=True)
        finally:
            stack.terminate(burst)
        seg("healthy", "after the load change", 60)
        for label, service, chaos, kind in FAULTS:
            httpx.post(f"{BASES[service]}/chaos", json=chaos, timeout=5.0).raise_for_status()
            try:
                seg("fault", label, fault_s, service=service, chaos=chaos, severity=kind)
            finally:
                _clear_all()
            seg("settle", f"after: {label}", settle_s)
        seg("healthy", "healthy traffic, final", holdout_min * 60)
    finally:
        _clear_all()
        stack.terminate(traffic)
    end = time.time()
    time.sleep(20)  # let Prometheus scrape the last samples

    mon = system.monitoring
    assert mon is not None
    rows: dict[str, Any] = {}
    for name, promql in request_queries(mon.window).items():
        scoped = scope_promql(promql, system.prometheus_system_label, system.system_id)  # only this system's series, as the live monitor reads them
        resp = httpx.get(f"{stack.PROMETHEUS}/api/v1/query_range", params={"query": scoped, "start": t0, "end": end, "step": mon.interval_s}, timeout=30).json()
        rows[name] = [{"service": r["metric"].get("service"), "values": [[float(t), float(v)] for t, v in r["values"]]} for r in resp["data"]["result"]]
    DATASETS.mkdir(parents=True, exist_ok=True)
    out = DATASETS / f"anomaly_{datetime.fromtimestamp(t0, timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
    out.write_text(json.dumps({"system_file": str(SYSTEM_FILE.relative_to(ROOT)).replace("\\", "/"), "step_s": mon.interval_s, "window": mon.window,
                               "start": t0, "end": end, "segments": segments, "series": rows}, indent=1), encoding="utf-8")
    log(f"dataset -> {out.relative_to(ROOT)}")
    return out


# --- replay ---------------------------------------------------------------------------------------------------------

def _samples(data: dict[str, Any]) -> tuple[list[float], dict[float, dict[str, tuple[float, float, float | None]]]]:
    """Per timestamp, per service: (requests, errors, p95)."""
    by: dict[float, dict[str, list[Any]]] = {}
    for name, idx in (("requests", 0), ("errors", 1), ("p95", 2)):
        for row in data["series"][name]:
            svc = row["service"]
            for t, v in row["values"]:
                if v != v:  # NaN
                    continue
                by.setdefault(t, {}).setdefault(svc, [0.0, 0.0, None])[idx] = v
    return sorted(by), {t: {s: tuple(x) for s, x in d.items()} for t, d in by.items()}


def _confirmed(flags: list[bool], need: int) -> list[bool]:
    out, run = [], 0
    for f in flags:
        run = run + 1 if f else 0
        out.append(run >= need)
    return out


class _Alternative:
    """Ablation only (not used by the agents): another scikit-learn novelty model, or no model at all, under the SAME rule as the forest path:
    the model calls the sample unusual (below its 1 % training-score quantile) AND a health signal is at least the minimum change above usual.
    Features are robust-scaled (median / IQR, with floors) because distance- and kernel-based models need comparable units."""

    FLOORS = np.array([0.02, 0.1, 0.05])  # 2 points of 5xx share, 0.1 decade of latency, 0.05 decade of request rate

    def __init__(self, kind: str, floors: tuple[float, float]) -> None:
        self.kind, self.floors, self.m = kind, floors, {}

    def _z(self, svc: str, raw: np.ndarray) -> np.ndarray:
        med, scale = self.m[svc][1], self.m[svc][2]
        x = _transform(raw)
        x[:, :2] = np.maximum(x[:, :2], med[:2])  # better than usual never counts
        return (x - med) / scale

    def fit(self, data: dict[str, list[tuple[float, float, float]]]) -> None:
        for svc, vecs in data.items():
            if len(vecs) < 20:
                continue
            raw = np.asarray(vecs, dtype=float)
            x = _transform(raw)
            med = np.median(x, axis=0)
            q1, q3 = np.percentile(x, [25, 75], axis=0)
            self.m[svc] = [None, med, np.maximum(q3 - q1, self.FLOORS), np.median(raw, axis=0), None]
            if self.kind == "none":
                continue
            model = {"one_class_svm": lambda: OneClassSVM(nu=0.01, gamma="scale"),
                     "local_outlier_factor": lambda: LocalOutlierFactor(n_neighbors=20, novelty=True),
                     "elliptic_envelope": lambda: EllipticEnvelope(support_fraction=0.9, random_state=0)}[self.kind]()
            z = self._z(svc, raw)
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                model.fit(z)
                self.m[svc][0], self.m[svc][4] = model, float(np.quantile(model.score_samples(z), 0.01))

    def flags(self, vecs: dict[str, tuple[float, float, float]]) -> set[str]:
        out = set()
        for svc, v in vecs.items():
            if svc not in self.m:
                continue
            model, _, _, usual, cut = self.m[svc]
            if not (v[0] > usual[0] + self.floors[0] or v[1] > usual[1] + self.floors[1]):
                continue
            if model is None:
                out.add(svc)
                continue
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                if model.score_samples(self._z(svc, np.asarray([v], dtype=float)))[0] < cut:
                    out.add(svc)
        return out


ABLATION = ("baseline_only", "svm_alone", "lof_alone", "elliptic_alone")
ABLATION_KIND = {"baseline_only": "none", "svm_alone": "one_class_svm", "lof_alone": "local_outlier_factor", "elliptic_alone": "elliptic_envelope"}


def replay(path: Path) -> dict[str, Any]:
    path = path.resolve()
    data = json.loads(path.read_text(encoding="utf-8"))
    system = load_system_file(ROOT / data["system_file"])
    assert system.monitoring is not None
    mon = system.monitoring.model_copy(update={"interval_s": float(data["step_s"])})  # replay at the cadence the data was recorded with
    cfg = mon.anomaly.model_copy(update={"enabled": True})
    w = window_seconds(mon.window)
    times, samples = _samples(data)
    train = next(s for s in data["segments"] if s["kind"] == "train")
    services = [s.id for s in system.services]

    # Training: exactly what the live monitor does (healthy samples of the training period; there were no incidents)
    history = {svc: [(t, v) for t in times if train["start"] <= t <= train["end"] and svc in samples[t]
                     and (v := to_vector(*samples[t][svc][:2], samples[t][svc][2], w, mon.min_requests)) is not None] for svc in services}
    models = AnomalyModels(cfg)
    training = healthy_training_set(system, history, [], until=train["end"])
    models.fit(training)
    alternatives = {n: _Alternative(ABLATION_KIND[n], (cfg.min_error_ratio_change, cfg.min_latency_change_s)) for n in ABLATION}
    for alt in alternatives.values():
        alt.fit(training)

    health = SystemStatus.model_validate({"system_id": system.system_id, "status": "healthy", "checked_at": "replay", "services": [], "verification_ok": True})
    names = ("threshold", "learned", "forest_only", "combined", *ABLATION)
    raw: dict[str, list[bool]] = {n: [] for n in names}
    who: list[dict[str, list[str]]] = []
    scored = [t for t in times if t > train["end"]]
    # every learned variant gets the live monitor's duration rule: a service counts once it has been flagged longer than the metric window
    need = persist_checks(cfg.min_duration_s, w, mon.interval_s)
    lasting = {n: Persistence(need) for n in ("learned", "forest_only", *ABLATION)}
    for t in scored:
        cur = samples[t]
        snap = MetricsSnapshot(requests={s: v[0] for s, v in cur.items()}, errors_5xx={s: v[1] for s, v in cur.items()},
                               p95_latency_s={s: v[2] for s, v in cur.items() if v[2] is not None})
        thr = evaluate(system, mon, health, snap)
        vecs = {s: v for s in cur if (v := to_vector(cur[s][0], cur[s][1], cur[s][2], w, mon.min_requests)) is not None}
        verdicts = models.score(vecs)
        learned = lasting["learned"].update({s for s, v in verdicts.items() if v.anomalous})
        forest = lasting["forest_only"].update({s for s, v in verdicts.items() if v.unusual and any(v.values[f] > v.usual[f] + models._floor(f) for f in HEALTH)})
        raw["threshold"].append(bool(thr))
        raw["learned"].append(bool(learned))
        raw["forest_only"].append(bool(forest))
        raw["combined"].append(bool(thr) or bool(learned))
        row = {"threshold": sorted(thr), "learned": sorted(learned), "forest_only": sorted(forest), "combined": sorted(set(thr) | learned),
               "range": sorted(s for s in learned if "range" in verdicts[s].by), "forest": sorted(s for s in learned if "forest" in verdicts[s].by)}
        for n, alt in alternatives.items():
            hit = lasting[n].update(alt.flags(vecs))
            raw[n].append(bool(hit))
            row[n] = sorted(hit)
        who.append(row)
    conf = {n: _confirmed(raw[n], mon.confirm_checks) for n in names}

    # Fault detection time: the first confirmed alarm while the fault is active
    faults = []
    for s in (x for x in data["segments"] if x["kind"] == "fault"):
        row: dict[str, Any] = {"label": s["label"], "severity": s["severity"], "service": s["service"]}
        for n in names:
            hit = next(((t, i) for i, t in enumerate(scored) if s["start"] < t <= s["end"] and conf[n][i]), None)
            row[n] = round(hit[0] - s["start"], 1) if hit else None
            if n == "learned" and hit:
                row["learned_by"] = {"range": who[hit[1]]["range"], "forest": who[hit[1]]["forest"]}
        faults.append(row)

    # False alarms: confirmed alarm episodes in clean time. Right after a fault its errors/latency are still inside the
    # metric window, so the first (window + confirmations + 15 s) of a settle period is not clean time, for both detectors alike.
    grace = w + mon.confirm_checks * mon.interval_s + 15

    def clean(t: float) -> bool:
        for s in data["segments"]:
            if s["kind"] == "healthy" and s["start"] <= t <= s["end"]:
                return True
            if s["kind"] == "settle" and s["start"] + grace <= t <= s["end"]:
                return True
        return False

    clean_idx = [i for i, t in enumerate(scored) if clean(t)]
    clean_s = len(clean_idx) * mon.interval_s
    alarms: dict[str, list[dict[str, Any]]] = {n: [] for n in names}
    for n in names:
        prev = False
        for i in clean_idx:
            on = conf[n][i]
            if on and not (prev and i - 1 in clean_idx):
                seg = next(s for s in data["segments"] if s["start"] <= scored[i] <= s["end"])
                alarms[n].append({"t": scored[i], "segment": seg["label"], "services": who[i][n]})
            prev = on
    return {
        "dataset": str(path.relative_to(ROOT)).replace("\\", "/"),
        "recorded": datetime.fromtimestamp(data["start"], timezone.utc).isoformat(timespec="seconds"),
        "interval_s": mon.interval_s, "window": mon.window, "confirm_checks": mon.confirm_checks,
        "thresholds": {"error_rate": mon.error_rate_threshold, "p95_latency_s": mon.p95_latency_s},
        "training": {"minutes": round((train["end"] - train["start"]) / 60, 1), "samples": {s: len(v) for s, v in history.items() if v},
                     "models": sorted(models.models), "no_model": models.notes, "config": cfg.model_dump()},
        "learned_ranges": {s: {f: round(float(m.upper[FEATURES.index(f)]), 4) for f in HEALTH} for s, m in models.models.items()},
        "faults": faults,
        "learned_checks_needed": need,
        "clean_minutes": round(clean_s / 60, 1),
        "false_alarms": {n: len(v) for n, v in alarms.items()},
        "false_alarm_details": alarms,
    }


# --- report ----------------------------------------------------------------------------------------------------------

LABEL = {
    "threshold": "Static thresholds (5xx > 20 %, p95 > 1 s)",
    "learned": "Learned detector",
    "combined": "Thresholds + learned detector (what Monitoring runs)",
    "baseline_only": "Learned per-service baseline only, no model",
    "forest_only": "Isolation Forest alone",
    "svm_alone": "One-Class SVM alone",
    "lof_alone": "Local Outlier Factor alone",
    "elliptic_alone": "Elliptic Envelope alone",
}
MAIN = ["threshold", "learned", "combined"]
ABL = ["baseline_only", "forest_only", "svm_alone", "lof_alone", "elliptic_alone"]


def _fmt(v: float | None) -> str:
    return "missed" if v is None else f"{v:.0f} s"


def _row(r: dict[str, Any], k: str) -> str:
    found = [f[k] for f in r["faults"] if f[k] is not None]
    mean = f"{sum(found) / len(found):.0f} s" if found else "-"
    return f"| {LABEL[k]} | {len(found)} / {len(r['faults'])} | {mean} | {r['false_alarms'][k]} |"


def write_report(r: dict[str, Any]) -> None:
    REPORT_JSON.parent.mkdir(parents=True, exist_ok=True)
    REPORT_JSON.write_text(json.dumps(r, indent=1), encoding="utf-8")
    both = [f for f in r["faults"] if f["threshold"] is not None and f["learned"] is not None]
    subtle = [f for f in r["faults"] if f["severity"] == "subtle"]
    head = "| Detector | Faults found | Mean detection time (of the faults it found) | False alarms in %.0f min of healthy traffic |" % r["clean_minutes"]
    lines = [
        "# Learned anomaly detection vs. thresholds",
        "",
        f"Generated by `scripts/anomaly_benchmark.py evaluate {r['dataset']}`: a deterministic replay of one recording of the real Docker commerce "
        f"system ({r['recorded']}), so anyone can reproduce these numbers from the committed dataset.",
        "",
        "## Result",
        "",
        head, "|---|---|---|---|",
        *[_row(r, k) for k in MAIN],
        "",
        f"- **Subtle faults** (below the static thresholds): the learned detector found {sum(f['learned'] is not None for f in subtle)} of {len(subtle)}, "
        f"the thresholds {sum(f['threshold'] is not None for f in subtle)}.",
        "- **Faults both found**: " + "; ".join(f"{f['label']}: thresholds {_fmt(f['threshold'])}, learned {_fmt(f['learned'])}" for f in both) + ".",
        "- **False alarms**: none for either detector in %.0f minutes of healthy traffic, including a 3x load change." % r["clean_minutes"]
        if not any(r["false_alarms"][k] for k in MAIN) else "- **False alarms**: see below.",
        "",
        f"Detection time = from the moment the fault was injected until it was confirmed ({r['confirm_checks']} bad samples in a row, one sample every "
        f"{r['interval_s']:.0f} s, metrics over a {r['window']} window), so it includes the time the fault needs to show in the window. "
        f"A learned finding must first last longer than the metric window ({r.get('learned_checks_needed', 1)} flagged samples in a row): a short burst of "
        "slow requests keeps the window's p95 high for exactly one window, a fault stays. That costs the learned detector about half a minute of "
        "detection time and removed every false alarm of the long healthy recording ([ANOMALY_SOAK_REPORT.md](ANOMALY_SOAK_REPORT.md)).",
        "",
        "## Per fault",
        "",
        "| Fault | Kind | " + " | ".join(LABEL[k] for k in MAIN) + " |",
        "|---|---|" + "---|" * len(MAIN),
        *[f"| {f['label']} | {f['severity']} | " + " | ".join(_fmt(f[k]) for k in MAIN) + " |" for f in r["faults"]],
        "",
        "*subtle* = below the static thresholds (5xx share %.0f %%, p95 %.1f s); *obvious* = above them." % (r["thresholds"]["error_rate"] * 100, r["thresholds"]["p95_latency_s"]),
        "",
        "## What does the work (ablation)",
        "",
        "The learned detector has two parts: a learned per-service baseline (normal range of the 5xx share and the p95 latency, from the healthy "
        "history) and an Isolation Forest over the 5xx share, latency and request rate together. To see which part finds the faults, the same "
        "recording was replayed with the baseline alone and with each scikit-learn novelty model alone (each under the same rule: the model calls the "
        "sample unusual AND a health signal is at least the minimum change above usual).",
        "",
        head, "|---|---|---|---|",
        *[_row(r, k) for k in ABL],
        "",
        "**Honest reading:**",
        "",
        "- On this recording **the learned per-service baseline does all the work**. It alone finds every fault the full detector finds, with no false "
        "alarm. The gain over the static thresholds comes from limits that fit each service (its own usual level plus a minimum change: 2 points of "
        "5xx share, 50 ms of p95), not from a model.",
        "- **The Isolation Forest alone finds %d of %d.** It cannot extrapolate: a value beyond everything it was trained on is isolated like the most "
        "extreme training point (70 ms and 3 s of latency get the same score), and the 5xx share was 0 throughout training, so the forest has nothing "
        "to split on there. It is kept for unusual *combinations*%s." % (
            sum(f["forest_only"] is not None for f in r["faults"]), len(r["faults"]),
            "; in this recording it found no fault the learned range did not" if not any(f.get("learned_by", {}).get("forest") and not f.get("learned_by", {}).get("range") for f in r["faults"]) else ""),
        "- A One-Class SVM alone matches the baseline here; no model did better than the baseline.",
        "- *Normal* does depend on context: the long healthy recording showed the gateway's p95 rising from 24 ms to 80-180 ms at 3x traffic. That is "
        "now handled by the baseline itself, not by a model: the usual level and range are taken from the training samples at about the current load "
        "(see below).",
        "",
        "## False alarms",
        "",
    ]
    any_fa = False
    for k in MAIN + ABL:
        for a in r["false_alarm_details"][k]:
            any_fa = True
            lines.append(f"- {LABEL[k]}: {datetime.fromtimestamp(a['t'], timezone.utc).strftime('%H:%M:%S')} UTC during \"{a['segment']}\" ({', '.join(a['services']) or '-'})")
    if not any_fa:
        lines.append(f"No detector raised a confirmed alarm in {r['clean_minutes']:.0f} minutes of healthy traffic (held-out period, a 3x load change, "
                     "the quiet part of every recovery period).")
    lines += ["", f"That is {r['clean_minutes'] / 60:.1f} hours of observation: zero alarms there does not prove a false-alarm rate of zero.", ""]
    tr = r["training"]
    lines += [
        "## How the learned detector works", "",
        f"- One model per service, trained on {tr['minutes']:.0f} minutes of healthy history ({', '.join(f'{s}: {c}' for s, c in tr['samples'].items())} samples). "
        "In live monitoring the history comes from Prometheus without incident periods and threshold breaches, and the models are re-fitted every "
        f"{tr['config']['retrain_s']:.0f} s.",
        "- A health signal counts when it is above its learned normal range (upper fence Q3 + 3 IQR of the healthy history, robust to a few unnoticed faults in it) by the minimum change, or when the "
        "forest calls the whole sample unusual and the signal is at least the minimum change above its usual level.",
        "- The usual level and the range are **load-aware**: they come from the training samples whose request rate is within 1.5x of the current one. "
        "Below every learned load the lowest learned load is the reference (a fault that slows a service also lowers its throughput); above every "
        "learned load there is no verdict (more load may legitimately mean more latency) and the thresholds alone apply.",
        "- Only *higher* errors or latency count. A load change alone is never a fault.",
        "- Learned normal range over all loads (upper fence) per service: " + "; ".join(f"{s}: 5xx {v['error_ratio']:.1%}, p95 {v['p95_latency_s']:.3f} s" for s, v in r["learned_ranges"].items())
        + ". The demo is very regular, so the effective limit is the usual level plus the minimum change.",
        "",
        "## Limits", "",
        "- One recording of one system with steady synthetic traffic. Real traffic has daily cycles and noisier latency: the learned ranges would be "
        "wider and false alarms likelier.",
        "- Only the metric part of detection is compared. Health checks and dependency signals work the same in both cases.",
        *(["- The commerce system runs the detector in **shadow mode** (`monitoring.anomaly.detect: false`): it scores every cycle and reports verdicts at "
           "`GET /api/systems/{id}/anomaly`, but it does not open incidents until a team has compared it on their own traffic."]
          if not (load_system_file(SYSTEM_FILE).monitoring.anomaly.detect) else  # type: ignore[union-attr]
          ["- The commerce system lets the detector decide (`monitoring.anomaly.detect: true`): a lasting anomaly opens an incident like a threshold "
           "breach, Diagnosis gets its verdicts as evidence, and Verification confirms a repair only when it judges the services normal again."]),
        "",
    ]
    REPORT_MD.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    log(f"report -> {REPORT_MD.relative_to(ROOT)}, {REPORT_JSON.relative_to(ROOT)}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("record", "run"):
        sp = sub.add_parser(name)
        sp.add_argument("--train-min", type=float, default=12)
        sp.add_argument("--holdout-min", type=float, default=3)
        sp.add_argument("--fault-s", type=float, default=90)
        sp.add_argument("--settle-s", type=float, default=75)
    ev = sub.add_parser("evaluate")
    ev.add_argument("dataset", type=Path)
    a = p.parse_args()
    if a.cmd == "evaluate":
        r = replay(a.dataset.resolve())
    else:
        path = record(a.train_min, a.holdout_min, a.fault_s, a.settle_s)
        if a.cmd == "record":
            return
        r = replay(path)
    write_report(r)
    print(json.dumps({k: r[k] for k in ("faults", "false_alarms", "clean_minutes")}, indent=1))


if __name__ == "__main__":
    main()
