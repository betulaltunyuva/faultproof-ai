"""Long false-alarm check of the learned anomaly detection: hours of HEALTHY traffic with a changing load, no faults.

  python scripts/anomaly_soak.py record --hours 2      # healthy traffic, load cycling 1..15 req/s -> experiments/datasets/anomaly_soak_<time>.json
  python scripts/anomaly_soak.py record --hours 2 --system systems/notification.yaml
                                                       # another system: traffic goes to its own job submission (async.verify in its
                                                       # YAML), dataset and report get the system's name (docs/ANOMALY_SOAK_REPORT_NOTIFICATION.md)
  python scripts/anomaly_soak.py finish P              # the machine was switched off during a recording: build its dataset from the
                                                       # progress file P (*.partial.json) and Prometheus' history (kept 15 days)
  python scripts/anomaly_soak.py evaluate F [F ...]    # replay one or more recordings -> experiments/reports/anomaly_soak.json + docs/ANOMALY_SOAK_REPORT.md

Recording needs the demo system running and the backend NOT running. Two systems can be recorded at the same time (two processes). Evaluation is offline and deterministic. Several shorter
recordings (sessions on different days) add up; each is replayed on its own, starting cold, as a backend started for that session would.

The replay is walk-forward, like the live AnomalyMonitor: the models are re-fitted every ``retrain_s`` from the last ``train_lookback_s``
of history (minus the newest ``exclude_recent_s``; before there is enough history they are retried every 30 s), and every sample is
judged with the models of that moment. The detector starts with NO history, as a freshly started backend would, so the first hour
(models learned from a few minutes of one load level) is reported separately. An alarm = ``confirm_checks`` flagged samples in a row.
Every alarm in this recording is a false alarm: nothing was broken.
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
from anomaly_benchmark import _confirmed, _port_open, _samples, _traffic  # noqa: E402
from harness import ROOT, log  # noqa: E402

from app.adapters.system_registry import load_system_file  # noqa: E402
from app.agents.monitoring_agent import evaluate  # noqa: E402
from app.anomaly import AnomalyModels, Persistence, healthy_training_set, persist_checks, to_vector  # noqa: E402
from app.anomaly.features import window_seconds  # noqa: E402
from app.experiments import stack  # noqa: E402
from app.schemas.system import SystemStatus  # noqa: E402
from app.tools.metrics import MetricsSnapshot, request_queries  # noqa: E402
from app.tools.prometheus import scope_promql  # noqa: E402

SYSTEM_FILE = ROOT / "systems" / "commerce.yaml"
DATASETS = ROOT / "experiments" / "datasets"
REPORT_JSON = ROOT / "experiments" / "reports" / "anomaly_soak.json"
REPORT_MD = ROOT / "docs" / "ANOMALY_SOAK_REPORT.md"
CYCLE = [(10, 5.0), (5, 15.0), (5, 2.0), (5, 1.0), (5, 10.0)]  # (minutes, requests/s): 30 min, repeated (every load level twice an hour)
FIRST_CYCLE = [(20, 5.0), (10, 15.0), (10, 2.0), (10, 1.0), (10, 10.0)]  # the cycle of the first recordings, which did not store theirs
RETRY_WITHOUT_MODELS_S = 30.0
STREAMS = ("threshold", "learned", "first_version")  # first_version: the same models with one range over all loads and no duration rule


def _is_commerce(system_file: Path) -> bool:
    return system_file.resolve() == SYSTEM_FILE.resolve()


def _names(system_file: Path) -> tuple[str, Path, Path]:
    """Dataset prefix and report files: the commerce system keeps the original names, every other system gets its own."""
    if _is_commerce(system_file):
        return "anomaly_soak", REPORT_JSON, REPORT_MD
    stem = system_file.stem
    return f"anomaly_soak_{stem}", REPORT_JSON.with_name(f"anomaly_soak_{stem}.json"), REPORT_MD.with_name(f"ANOMALY_SOAK_REPORT_{stem.upper()}.md")


def _target(system: Any) -> tuple[str | None, dict[str, Any] | None]:
    """Where the healthy traffic goes: a queue system's own job submission (async.verify in its YAML), the commerce checkout otherwise."""
    verify = system.async_work.verify if system.async_work is not None else None
    if verify is None:
        return None, None
    return str(verify.submit_url), verify.body


def _clear(system: Any) -> None:
    for svc in system.services:
        if svc.base_url:
            try:
                httpx.delete(f"{str(svc.base_url).rstrip('/')}/chaos", timeout=3.0)
            except httpx.HTTPError:
                pass


def _reset(system_file: Path, system: Any) -> bool:
    """Faults cleared and the system's own verification transaction passing (commerce: the full reset of the experiments)."""
    if _is_commerce(system_file):
        return stack.reset_system()
    _clear(system)
    url, want = str(system.verification.endpoint), system.verification.expected_status

    def passes() -> bool:
        try:
            return httpx.get(url, timeout=10.0).status_code == want
        except httpx.HTTPError:
            return False

    return bool(stack.wait_until(lambda: all(passes() for _ in range(3)), 90, 3.0))


def _save_progress(partial: Path, system_file: Path, t0: float, step: float, window: str, segments: list[dict[str, Any]]) -> None:
    partial.write_text(json.dumps({"system_file": _rel(system_file), "start": t0, "step_s": step, "window": window, "load_cycle": _cycle(),
                                   "segments": segments}), encoding="utf-8")


def _rel(path: Path) -> str:
    return str(path.resolve().relative_to(ROOT)).replace("\\", "/")


def _cycle() -> list[dict[str, float]]:
    return [{"minutes": m, "rate": r} for m, r in CYCLE]


def finish(partial: Path) -> Path:
    """Dataset of a recording that was cut off: its finished segments, metrics read back from Prometheus."""
    prog = json.loads(partial.read_text(encoding="utf-8"))
    if not prog["segments"]:
        raise SystemExit("no finished segment in this recording")
    system_file = ROOT / prog.get("system_file", _rel(SYSTEM_FILE))
    out = _dump(system_file, prog["start"], prog["segments"][-1]["end"], prog["segments"],
                prog.get("load_cycle") or [{"minutes": m, "rate": r} for m, r in FIRST_CYCLE])
    partial.unlink()
    return out


def _dump(system_file: Path, t0: float, end: float, segments: list[dict[str, Any]], cycle: list[dict[str, float]] | None = None) -> Path:
    system = load_system_file(system_file)
    mon = system.monitoring
    assert mon is not None
    rows: dict[str, Any] = {}
    for name, promql in request_queries(mon.window).items():
        scoped = scope_promql(promql, system.prometheus_system_label, system.system_id)
        resp = httpx.get(f"{stack.PROMETHEUS}/api/v1/query_range", params={"query": scoped, "start": t0, "end": end, "step": mon.interval_s}, timeout=60).json()
        rows[name] = [{"service": r["metric"].get("service"), "values": [[float(t), float(v)] for t, v in r["values"]]} for r in resp["data"]["result"]]
    DATASETS.mkdir(parents=True, exist_ok=True)
    out = DATASETS / f"{_names(system_file)[0]}_{datetime.fromtimestamp(t0, timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.json"
    out.write_text(json.dumps({"system_file": _rel(system_file), "step_s": mon.interval_s, "window": mon.window,
                               "start": t0, "end": end, "load_cycle": cycle or _cycle(), "segments": segments, "series": rows}), encoding="utf-8")
    log(f"dataset -> {out.relative_to(ROOT)}")
    return out


def record(hours: float, system_file: Path = SYSTEM_FILE) -> Path:
    if _port_open(8000):
        raise SystemExit("the backend is running on port 8000: stop it first")
    system = load_system_file(system_file)
    log(f"resetting {system.name} ...")
    if not _reset(system_file, system):
        raise SystemExit(f"{system.name} is not healthy (is its demo running?)")
    url, body = _target(system)
    mon = system.monitoring
    assert mon is not None
    segments: list[dict[str, Any]] = []
    t0 = time.time()
    end_at = t0 + hours * 3600
    partial = DATASETS / f"{_names(system_file)[0]}_{datetime.fromtimestamp(t0, timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.partial.json"
    DATASETS.mkdir(parents=True, exist_ok=True)
    _save_progress(partial, system_file, t0, mon.interval_s, mon.window, segments)
    log(f"progress -> {partial.relative_to(ROOT)} (if this is cut off: python scripts/anomaly_soak.py finish {partial.relative_to(ROOT)})")
    try:
        i = 0
        while time.time() < end_at:
            minutes, rate = CYCLE[i % len(CYCLE)]
            seconds = min(minutes * 60, end_at - time.time())
            start = time.time()
            log(f"{rate:g} req/s for {seconds / 60:.0f} min")
            proc = _traffic(rate, url, body)
            try:
                time.sleep(seconds)
            finally:
                stack.terminate(proc)
            segments.append({"kind": "healthy", "label": f"{rate:g} req/s", "rate": rate, "start": start, "end": time.time()})
            _save_progress(partial, system_file, t0, mon.interval_s, mon.window, segments)
            i += 1
    finally:
        _clear(system)
    end = time.time()
    time.sleep(20)  # the last samples are scraped
    out = _dump(system_file, t0, end, segments)
    partial.unlink(missing_ok=True)
    return out


def replay(path: Path) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    system = load_system_file(ROOT / data["system_file"])
    assert system.monitoring is not None
    mon = system.monitoring.model_copy(update={"interval_s": float(data["step_s"])})
    cfg = mon.anomaly.model_copy(update={"enabled": True})
    w = window_seconds(mon.window)
    times, samples = _samples(data)
    services = [s.id for s in system.services]
    vec = {t: {s: v for s in samples[t] if (v := to_vector(*samples[t][s][:2], samples[t][s][2], w, mon.min_requests)) is not None} for t in times}
    health = SystemStatus.model_validate({"system_id": system.system_id, "status": "healthy", "checked_at": "replay", "services": [], "verification_ok": True})

    models, last_fit, fits = AnomalyModels(cfg), None, 0
    raw: dict[str, list[bool]] = {n: [] for n in STREAMS}
    instant: list[bool] = []  # a learned verdict in this sample, before the duration rule
    lasting = Persistence(persist_checks(cfg.min_duration_s, w, mon.interval_s))  # as the live monitor: flagged longer than the metric window
    who: list[dict[str, Any]] = []
    for t in times:
        due = last_fit is None or t - last_fit >= (cfg.retrain_s if models.models else RETRY_WITHOUT_MODELS_S)
        if due:
            hist = {svc: [(x, vec[x][svc]) for x in times if t - cfg.train_lookback_s <= x <= t and svc in vec[x]] for svc in services}
            fresh = AnomalyModels(cfg)
            fresh.fit(healthy_training_set(system, hist, [], until=t - cfg.exclude_recent_s))
            models, last_fit, fits = fresh, t, fits + 1
        cur = samples[t]
        snap = MetricsSnapshot(requests={s: v[0] for s, v in cur.items()}, errors_5xx={s: v[1] for s, v in cur.items()},
                               p95_latency_s={s: v[2] for s, v in cur.items() if v[2] is not None})
        thr = evaluate(system, mon, health, snap)
        models.load_aware = False  # the same models, judged as the first version did (one range over all loads, no duration rule)
        first = {s: v for s, v in models.score(vec[t]).items() if v.anomalous}
        models.load_aware = True
        verdicts = models.score(vec[t])
        flagged = {s for s, v in verdicts.items() if v.anomalous}
        instant.append(bool(flagged))
        learned = {s: verdicts[s] for s in lasting.update(flagged)}
        raw["threshold"].append(bool(thr))
        raw["learned"].append(bool(learned))
        raw["first_version"].append(bool(first))
        who.append({"threshold": sorted(thr), "learned": {s: v.as_dict() for s, v in learned.items()},
                    "first_version": {s: v.as_dict() for s, v in first.items()}, "models": sorted(models.models)})
    conf = {n: _confirmed(raw[n], mon.confirm_checks) for n in raw}

    seg_of = lambda t: next((s for s in data["segments"] if s["start"] <= t <= s["end"]), None)  # noqa: E731
    warm_end = data["start"] + 3600
    alarms: dict[str, list[dict[str, Any]]] = {n: [] for n in raw}
    for n in raw:
        for i, t in enumerate(times):
            if conf[n][i] and not (i and conf[n][i - 1]):
                s = seg_of(t)
                detail = who[i][n] if n == "threshold" else {k: {"by": v["by"], "values": v["values"], "usual": v["usual"]} for k, v in who[i][n].items()}
                alarms[n].append({"t": t, "at": datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds"), "first_hour": t < warm_end,
                                  "load": s["label"] if s else "between segments", "services": detail})
    scored_s = len(times) * mon.interval_s
    by_load: dict[str, dict[str, Any]] = {}
    for i, t in enumerate(times):
        s = seg_of(t)
        key = s["label"] if s else "between segments"
        row = by_load.setdefault(key, {"minutes": 0.0, **{n: 0 for n in STREAMS}})
        row["minutes"] += mon.interval_s / 60
        for n in raw:
            if conf[n][i] and not (i and conf[n][i - 1]):
                row[n] += 1
    no_model_s = sum(mon.interval_s for x in who if not x["models"])
    judged = sorted({svc for x in who for svc in x["models"]})
    return {
        "system_file": data["system_file"], "system_name": system.name,
        "services_judged": judged, "services_never_judged": [svc for svc in services if svc not in judged],
        "dataset": str(path.relative_to(ROOT)).replace("\\", "/"),
        "recorded": datetime.fromtimestamp(data["start"], timezone.utc).isoformat(timespec="seconds"),
        "hours": round(scored_s / 3600, 2),
        "interval_s": mon.interval_s, "window": mon.window, "confirm_checks": mon.confirm_checks,
        "config": cfg.model_dump(), "load_cycle": data.get("load_cycle") or [{"minutes": m, "rate": r} for m, r in FIRST_CYCLE],
        "model_fits": fits, "minutes_without_models": round(no_model_s / 60, 1),
        "false_alarms": {n: len(v) for n, v in alarms.items()},
        "false_alarms_after_first_hour": {n: sum(1 for a in v if not a["first_hour"]) for n, v in alarms.items()},
        "flagged_samples": {"threshold": sum(raw["threshold"]), "learned": sum(instant), "first_version": sum(raw["first_version"])},
        "learned_checks_needed": lasting.need,
        "by_load": {k: {**v, "minutes": round(v["minutes"], 1)} for k, v in by_load.items()},
        "false_alarm_details": alarms,
    }


def combine(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """Several recordings (sessions) as one result: counts add up, every session keeps its own line."""
    first = parts[0]
    by_load: dict[str, dict[str, Any]] = {}
    for r in parts:
        for k, v in r["by_load"].items():
            row = by_load.setdefault(k, {"minutes": 0.0, **{n: 0 for n in STREAMS}})
            for f in row:
                row[f] += v.get(f, 0)
    total = lambda key: {n: sum(r[key][n] for r in parts) for n in first[key]}  # noqa: E731
    if len({r["system_file"] for r in parts}) > 1:
        raise SystemExit("these recordings are of different systems: evaluate each system on its own")
    judged = sorted({svc for r in parts for svc in r["services_judged"]})
    return {
        "system_file": first["system_file"], "system_name": first["system_name"],
        "services_judged": judged, "services_never_judged": [svc for svc in first["services_never_judged"] if svc not in judged],
        "dataset": ", ".join(r["dataset"] for r in parts),
        "recorded": ", ".join(r["recorded"] for r in parts),
        "sessions": [{k: r[k] for k in ("dataset", "recorded", "hours", "load_cycle", "false_alarms", "false_alarms_after_first_hour", "minutes_without_models")} for r in parts],
        "hours": round(sum(r["hours"] for r in parts), 2),
        **{k: first[k] for k in ("interval_s", "window", "confirm_checks", "config", "load_cycle", "learned_checks_needed")},
        "model_fits": sum(r["model_fits"] for r in parts),
        "minutes_without_models": round(sum(r["minutes_without_models"] for r in parts), 1),
        "false_alarms": total("false_alarms"),
        "false_alarms_after_first_hour": total("false_alarms_after_first_hour"),
        "flagged_samples": total("flagged_samples"),
        "by_load": {k: {**v, "minutes": round(v["minutes"], 1)} for k, v in by_load.items()},
        "false_alarm_details": {n: [a for r in parts for a in r["false_alarm_details"][n]] for n in first["false_alarm_details"]},
    }


def _honest_reading(sessions: list[dict[str, Any]]) -> list[str]:
    """Says which session tests the two rules: one where the first version raised no false alarm cannot show that they are needed."""
    hard = [x for x in sessions if x["false_alarms"]["first_version"]]
    easy = [x for x in sessions if not x["false_alarms"]["first_version"]]
    if not hard or not easy:
        return []
    return [
        "**Honest reading.** The two rules (load-aware range, duration rule) were developed on the first session and then frozen; the later "
        "session was recorded afterwards and never used to change them. In " + ", ".join(f"`{x['dataset']}`" for x in easy)
        + " the first version raised no false alarm either: latency did not rise with load and there were no bursts that day. That "
        "recording confirms that the rules raise no false alarm, but it does not test them as hard as "
        + ", ".join(f"`{x['dataset']}` (first version: {x['false_alarms']['first_version']})" for x in hard) + ".",
        "",
    ]


def write_report(r: dict[str, Any]) -> None:
    _, report_json, report_md = _names(ROOT / r["system_file"])
    report_json.parent.mkdir(parents=True, exist_ok=True)
    report_json.write_text(json.dumps(r, indent=1), encoding="utf-8", newline="\n")
    fa, late = r["false_alarms"], r["false_alarms_after_first_hour"]
    lines = [
        "# Learned anomaly detection: long false-alarm check" + ("" if _is_commerce(ROOT / r["system_file"]) else f" ({r['system_name']})"),
        "",
        f"Generated by `scripts/anomaly_soak.py evaluate {r['dataset']}` (recorded {r['recorded']}). Raw numbers: "
        f"[{_rel(report_json)}](../{_rel(report_json)}).",
        "",
        f"**{r['hours']} hours of healthy traffic on the real Docker {r['system_name']} system (`{r['system_file']}`), no fault at all"
        + (f", in {len(r['sessions'])} sessions (" + "; ".join(f"{x['recorded']}: {x['hours']} h" for x in r["sessions"]) + ")" if len(r.get("sessions", [])) > 1 else "")
        + ".** The load cycles: "
        + " / ".join(dict.fromkeys(", ".join(f"{c['minutes']:g} min at {c['rate']:g} req/s" for c in x["load_cycle"]) for x in r.get("sessions") or [r]))
        + ". Every alarm here is a false alarm.",
        "",
        f"Replayed as the live monitor runs (walk-forward): models re-fitted every {r['config']['retrain_s']:g} s from the last "
        f"{r['config']['train_lookback_s']:g} s, a sample every {r['interval_s']:g} s. A learned finding needs the service flagged in "
        f"{r['learned_checks_needed']} samples in a row (longer than the {r['window']} metric window), then an alarm = {r['confirm_checks']} findings in a row. "
        f"The detector starts with no history, like a freshly started backend ({r['model_fits']} fits; {r['minutes_without_models']} min without models at the start).",
        "",
        "| Detector | False alarms, whole recording | False alarms after the first hour | Samples flagged at all (before the duration rule and confirmation) |",
        "|---|---|---|---|",
        f"| Static thresholds | {fa['threshold']} | {late['threshold']} | {r['flagged_samples']['threshold']} |",
        f"| Learned detector (what Monitoring runs) | {fa['learned']} | {late['learned']} | {r['flagged_samples']['learned']} |",
        f"| Learned detector, first version: one range over all loads, no duration rule (same models) | {fa['first_version']} | "
        f"{late['first_version']} | {r['flagged_samples']['first_version']} |",
        "",
        "The first version is replayed from the same fitted models with the two rules switched off, so the difference is the rules alone.",
        "",
        f"Services judged by the learned detector: {', '.join(r['services_judged']) or 'none'}."
        + (f" Never judged: {', '.join(r['services_never_judged'])}: no HTTP requests of their own were measured for them in this traffic "
           "(a datastore or a queue answers none at all; other services are called only by requests this traffic does not send, such as reading "
           "a result), so they never "
           "had the healthy samples a model needs; their health checks (and, on a queue system, the async observer) watch them instead."
           if r["services_never_judged"] else ""),
        "",
        "## Per session",
        "",
        "| Recording | Hours | False alarms: thresholds / learned / first version |",
        "|---|---|---|",
        *[f"| {x['dataset']} | {x['hours']} | {x['false_alarms']['threshold']} / {x['false_alarms']['learned']} / {x['false_alarms']['first_version']} |"
          for x in r.get("sessions") or [r]],
        "",
        *_honest_reading(r.get("sessions") or [r]),
        "## By load level",
        "",
        "| Load | Minutes | False alarms (thresholds) | False alarms (learned) | False alarms (first version) |",
        "|---|---|---|---|---|",
    ]
    for k, v in sorted(r["by_load"].items(), key=lambda kv: (kv[0] == "between segments", float(kv[0].split()[0]) if kv[0][0].isdigit() else 0)):
        lines.append(f"| {k} | {v['minutes']} | {v['threshold']} | {v['learned']} | {v['first_version']} |")
    lines += ["", "## Every false alarm", ""]
    if not any(r["false_alarm_details"].values()):
        lines.append("None.")
    for n, items in r["false_alarm_details"].items():
        for a in items:
            lines.append(f"* {n}, {a['at']}{' (first hour)' if a['first_hour'] else ''}, load {a['load']}: `{json.dumps(a['services'])}`")
    report_md.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")
    log(f"-> {report_md.relative_to(ROOT)}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    rec = sub.add_parser("record")
    rec.add_argument("--hours", type=float, default=2)
    rec.add_argument("--system", type=Path, default=SYSTEM_FILE, help="system file (default: systems/commerce.yaml)")
    fin = sub.add_parser("finish")
    fin.add_argument("progress", type=Path)
    ev = sub.add_parser("evaluate")
    ev.add_argument("datasets", type=Path, nargs="+")
    a = p.parse_args()
    if a.cmd == "record":
        paths = [record(a.hours, a.system.resolve())]
    elif a.cmd == "finish":
        paths = [finish(a.progress.resolve())]
    else:
        paths = [d.resolve() for d in a.datasets]
    write_report(combine([replay(x) for x in paths]))


if __name__ == "__main__":
    main()
