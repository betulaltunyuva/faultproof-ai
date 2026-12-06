"""Judge ONE metric of ONE service from its history: data quality, baseline, trend, transient vs sustained, threshold proximity, forecast.

Pure functions of ``(series, config, now)``: samples newer than ``now`` are never used (so a forecast can never contain the future).
"""

from __future__ import annotations

import math

from app.predictive.model import Baseline, DataQuality, Forecast, Point, Projection, RiskFactor, Series, Signal, Trend
from app.predictive.stats import ewma, excursions, kendall_tau, persistence, residual_std, robust_baseline, theil_sen
from app.schemas.system import PredictiveConfig

Z_ELEVATED = 3.0


def assess_quality(points: list[Point], cfg: PredictiveConfig, now: float, future: int) -> tuple[DataQuality, list[Point]]:
    """Missing / insufficient / stale / gappy / warming-up are stated, never silently treated as normal. Returns the quality and the points the analysis may use."""
    step = cfg.step_s
    if not points:
        return DataQuality(state="missing", future_points_ignored=future, detail="no samples"), []
    age = now - points[-1].t
    # Only the data after the last large gap is one continuous observation (a gap = scrape outage or a restart of the target).
    start = 0
    max_gap = 0.0
    for i in range(1, len(points)):
        g = points[i].t - points[i - 1].t
        if g > 4 * step:
            start = i
            max_gap = max(max_gap, g)
    window = points[start:]
    base = DataQuality(state="ok", samples=len(window), newest_age_s=round(age, 1), max_gap_s=round(max_gap, 1) if max_gap else None, future_points_ignored=future)
    if age > cfg.max_staleness_s:
        return base.model_copy(update={"state": "stale", "detail": f"newest sample is {age:.0f}s old (limit {cfg.max_staleness_s:.0f}s)"}), []
    started_ago = now - window[0].t
    restarted = start > 0 or started_ago < cfg.lookback_s - 2 * step  # the series began (or resumed) inside the window
    if restarted and now - window[0].t < cfg.warmup_s:
        return base.model_copy(update={"state": "warming_up", "detail": f"series (re)started {started_ago:.0f}s ago (warm-up {cfg.warmup_s:.0f}s)"}), []
    if len(window) < cfg.min_samples:
        why = f"; data resumed after a gap of {max_gap:.0f}s" if start > 0 else ""
        return base.model_copy(update={"state": "insufficient", "detail": f"{len(window)} samples (need {cfg.min_samples}){why}"}), []
    span = window[-1].t - window[0].t
    expected = int(span / step) + 1
    coverage = len(window) / expected if expected else 0.0
    base = base.model_copy(update={"expected": expected, "coverage": round(coverage, 2)})
    if coverage < cfg.min_coverage:
        return base.model_copy(update={"state": "gappy", "detail": f"only {coverage:.0%} of the expected samples are present"}), []
    return base, window


def _fit_forecast(ts: list[float], vs: list[float], slope: float, intercept: float, cfg: PredictiveConfig, now: float, threshold: float | None, direction: str,
                  unit: str, trend: Trend) -> Forecast:
    span = ts[-1] - ts[0]
    sd = residual_std(ts, vs, slope, intercept)
    last_fit = intercept + slope * (ts[-1] - ts[0])
    limits = ["Linear extrapolation of the recent trend: the real behaviour may bend (saturation, a restart, a recovering dependency).",
              "An expectation about telemetry, not a failure time and not a probability."]
    if not trend.linear:
        limits.append(f"The trend is not linear ({trend.linearity_note}): a straight line {'under' if 'accelerat' in trend.linearity_note else 'over'}estimates the change.")
    out: list[Projection] = []
    for h in sorted(cfg.horizons_min):
        h_s = h * 60.0
        if h_s < 2 * cfg.step_s:
            out.append(Projection(horizon_min=h, supported=False, reason=f"shorter than two sampling steps ({cfg.step_s:.0f}s)"))
            continue
        if h_s > cfg.max_horizon_ratio * span:
            out.append(Projection(horizon_min=h, supported=False, reason=f"the {span / 60:.1f} min of fitted history does not support looking {h:g} min ahead"))
            continue
        value = last_fit + slope * h_s
        low, high = value - 2 * sd, value + 2 * sd
        if unit in ("ratio", "s", "bytes", "jobs", "jobs/s", "req/s", "cores", "x budget"):
            value, low, high = max(0.0, value), max(0.0, low), max(0.0, high)
        if unit == "ratio":
            value, low, high = min(1.0, value), min(1.0, low), min(1.0, high)
        may = could = None
        if threshold is not None:
            if direction == "up_bad":
                may, could = value >= threshold, high >= threshold
            else:
                may, could = value <= threshold, low <= threshold
        out.append(Projection(horizon_min=h, value=round(value, 6), low=round(low, 6), high=round(high, 6), may_reach_threshold=may, could_reach_threshold=could))
    return Forecast(made_at=now, fitted_samples=len(ts), fitted_span_s=round(span, 1), projections=out, limits=limits)


def analyze_series(series: Series, cfg: PredictiveConfig, now: float, label: str, kind: str, floor: float = 0.0, min_level: float = 0.0, with_samples: bool = False) -> Signal:
    usable = [p for p in series.points if p.t <= now]
    future = len(series.points) - len(usable)
    quality, window = assess_quality(usable, cfg, now, future)
    sig = Signal(service=series.service, metric=series.metric, label=label, unit=series.unit, direction=series.direction, threshold=series.threshold, quality=quality)
    if series.note and not usable:
        sig.quality = quality.model_copy(update={"detail": series.note})
        sig.missing.append(series.note)
    if not quality.usable:
        sig.missing.append(f"{label}: {sig.quality.detail or quality.state}")
        sig.risk = "UNKNOWN"
        return sig

    sgn = 1.0 if series.direction == "up_bad" else -1.0
    ts = [p.t for p in window]
    vs = [p.v for p in window]
    ys = [sgn * v for v in vs]
    n = len(vs)
    sm_v = ewma(vs)
    sm_y = [sgn * v for v in sm_v]
    current = sm_v[-1]
    sig.current, sig.latest, sig.latest_t = current, vs[-1], ts[-1]

    # Baseline from the older half of the window: robust against a few outliers.
    nb = max(6, n // 2)
    med, scale = robust_baseline(vs[:nb], floor=max(floor, 1e-9))
    scale = max(scale, 0.05 * abs(med))
    sig.baseline = Baseline(median=med, scale=scale, samples=nb, from_t=ts[0], to_t=ts[nb - 1])
    z = sgn * (current - med) / scale
    sig.deviation = round(z, 2)

    # Trend of the recent window (Theil-Sen slope, rank correlation, persistence)
    tn = max(cfg.min_samples, int(n * 0.7))
    tts, tvs, tys = ts[-tn:], vs[-tn:], ys[-tn:]
    slope_v, icpt_v = theil_sen(tts, tvs)
    slope_y = sgn * slope_v
    tau = sgn * kendall_tau(sm_v[-tn:])
    pers = persistence(sm_y[-tn:], 1)
    window_s = tts[-1] - tts[0]
    denom = max(abs(med), scale)
    rel_change = slope_y * window_s / denom if denom else 0.0
    half = len(tts) // 2
    linear, note = True, ""
    if half >= 4:
        s1, _ = theil_sen(tts[:half], tys[:half])
        s2, _ = theil_sen(tts[half:], tys[half:])
        if s1 > 0 and s2 > 1.5 * s1:
            linear, note = False, "accelerating"
        elif s1 > 0 and s2 < 0.67 * s1:
            linear, note = False, "levelling off"
        elif s1 <= 0 < s2:
            linear, note = False, "recent change of direction"
    trend = Trend(slope_per_min=round(slope_v * 60, 6), tau=round(tau, 2), persistence=round(pers, 2), rel_change=round(rel_change, 2), window_s=round(window_s, 1), linear=linear, linearity_note=note)
    sig.trend = trend

    meaningful = (current >= min_level) if series.direction == "up_bad" else (med >= max(min_level, 2 * floor))
    trending = slope_y > 0 and tau >= 0.5 and pers >= 0.6 and rel_change >= cfg.min_rel_change and meaningful

    # Excursions: how long has the metric been clearly above its normal, and was it only short bursts?
    flags = [(y - sgn * med) / scale >= Z_ELEVATED for y in ys]
    runs = excursions(flags)
    last_run = runs[-1] if runs and runs[-1][1] == n - 1 else None
    run_s = (ts[-1] - ts[last_run[0]] + cfg.step_s) if last_run else 0.0
    sig.onset_t = ts[last_run[0]] if last_run else None
    sustained = bool(last_run) and run_s >= cfg.transient_s and meaningful
    sig.transient = bool(last_run) and not sustained and not trending
    short = [r for r in runs if r is not last_run and (ts[r[1]] - ts[r[0]] + cfg.step_s) < cfg.transient_s * 2]
    sig.repeated_blips = len(short) if meaningful or series.direction == "down_bad" else 0
    if trending and sig.onset_t is None:  # the point where the smoothed series left its normal band
        for i in range(n):
            if (sm_y[i] - sgn * med) / scale >= 2.0:
                sig.onset_t = ts[i]
                break

    # Threshold proximity / observed breach
    thr = series.threshold
    if thr is not None:
        if series.direction == "up_bad":
            sig.proximity = round(current / thr, 3) if thr > 0 else None
            k = max(2, math.ceil(cfg.transient_s / cfg.step_s))
            sig.observed_breach = n >= k and all(v >= thr for v in vs[-k:])
        else:
            gap = med - thr
            sig.proximity = round((med - current) / gap, 3) if gap > 0 else None
            k = max(2, math.ceil(cfg.transient_s / cfg.step_s))
            sig.observed_breach = n >= k and all(v <= thr for v in vs[-k:]) and med > thr
    elif series.direction == "down_bad" and med > 0:
        sig.proximity = round(max(0.0, (med - current) / med), 3)

    if sig.repeated_blips >= 3:
        sig.kind = "intermittent_degradation"
    elif trending or sustained or sig.observed_breach:
        sig.kind = kind
    sig.degrading = trending or sustained or sig.observed_breach or sig.repeated_blips >= 3

    # Facts that explain the judgement
    r = sig.reasons
    unit = f" {series.unit}" if series.unit and series.unit != "ratio" else ""
    if trending:
        r.append(f"{label} rises steadily: {abs(slope_v) * 60:.4g}{unit}/min over {window_s / 60:.1f} min (rank correlation {tau:.2f}, {pers:.0%} of steps in that direction)"
                 if series.direction == "up_bad" else
                 f"{label} falls steadily: {abs(slope_v) * 60:.4g}{unit}/min over {window_s / 60:.1f} min (rank correlation {tau:.2f}, {pers:.0%} of steps in that direction)")
    if sustained:
        r.append(f"{label} has been {z:.1f} robust deviations from its normal ({med:.4g} -> {current:.4g}) for {run_s:.0f}s")
    if sig.transient:
        r.append(f"{label} deviates ({z:.1f} deviations) only briefly ({run_s:.0f}s < {cfg.transient_s:.0f}s): treated as a burst, not a trend")
    if sig.repeated_blips >= 3:
        r.append(f"{sig.repeated_blips} short degradations that recovered in between")
    if sig.observed_breach:
        r.append(f"{label} is at {current:.4g}, past its limit {thr:.4g} for at least {cfg.transient_s:.0f}s (already observed, not a forecast)")
    elif sig.proximity is not None and sig.degrading and thr is not None:
        r.append(f"{label} is at {sig.proximity:.0%} of its limit {thr:.4g}")
    if not linear:
        r.append(f"trend is not linear ({note})")

    # Forecast only on a reliable, rising trend
    if trending and tau >= 0.6 and len(tts) >= cfg.min_samples:
        sig.forecast = _fit_forecast(tts, tvs, slope_v, icpt_v, cfg, now, thr, series.direction, series.unit, trend)
    if with_samples:
        sig.last_samples = [Point(t=p.t, v=p.v) for p in window[-60:]]
    _signal_risk(sig, cfg, trending, sustained, run_s)
    return sig


def _signal_risk(sig: Signal, cfg: PredictiveConfig, trending: bool, sustained: bool, run_s: float) -> None:
    """The signal's own risk. Service-level context (criticality, dependencies, other signals) is added later by the assessment."""
    q = sig.quality
    reliability = (q.coverage or 0.0) * max(0.0, 1 - (q.newest_age_s or 0.0) / cfg.max_staleness_s)
    if not sig.degrading:
        sig.risk, sig.risk_index = "LOW", round(0.1 * reliability, 2)
        sig.factors = [RiskFactor(name="reliability", value=round(reliability, 2), note="no degradation visible in the measurements")]
        return
    z = max(0.0, sig.deviation or 0.0)
    rel = max(0.0, sig.trend.rel_change if sig.trend else 0.0)
    magnitude = min(1.0, max(z / 8.0, rel / 1.5))
    if trending and sig.trend:
        pers = max(0.0, min(1.0, 0.5 * sig.trend.tau + 0.5 * sig.trend.persistence))
    elif sustained:
        pers = min(1.0, run_s / (4 * max(cfg.transient_s, cfg.step_s)))
    else:
        pers = min(1.0, 0.25 * sig.repeated_blips)
    prox = min(1.0, max(0.0, sig.proximity)) if sig.proximity is not None else 0.3
    f = [
        RiskFactor(name="magnitude", value=round(magnitude, 2), note=f"{z:.1f} robust deviations from the baseline, trend change {rel:.0%} of baseline"),
        RiskFactor(name="persistence", value=round(pers, 2), note="how steadily / how long the deviation holds"),
        RiskFactor(name="threshold_proximity", value=round(prox, 2), note="share of the limit already used" if sig.proximity is not None else "no limit defined for this metric: neutral value"),
        RiskFactor(name="measurement_reliability", value=round(reliability, 2), note=f"{q.samples} samples, coverage {q.coverage}, newest {q.newest_age_s}s old"),
    ]
    idx = 0.30 * magnitude + 0.25 * pers + 0.25 * prox + 0.20 * reliability
    if sig.observed_breach:
        idx = max(idx, 0.75)
    sig.factors = f
    sig.risk_index = round(min(1.0, idx), 2)
    sig.risk = "HIGH" if sig.observed_breach else ("MEDIUM" if idx >= 0.4 else "LOW")
