"""Models of normal behaviour, one per service, learned from the service's own healthy history, and how a new sample is judged.

Two learned parts, because each misses what the other sees:

* an **Isolation Forest** over the 5xx share, p95 latency and request rate TOGETHER. It recognises an unusual combination (errors at a load
  level where there never were any, latency together with errors), but it cannot extrapolate: a value beyond everything it was trained on is
  isolated like the most extreme training point, so 70 ms and 3 s of latency get the same score when 60 ms was the most ever seen.
* the **learned normal range** of each health signal: its upper fence Q3 + 3 x IQR (Tukey's "far out" fence) over the training history.
  This covers exactly that blind spot. A fence from quartiles, not a high percentile: a fault that went unnoticed (no incident, below the
  thresholds) is still in the history, and a 99th percentile would make it part of "normal" as soon as it filled 1 % of the samples.

A health signal (5xx share or p95 latency) counts as anomalous when it is
  1. above its learned normal range by at least the minimum change (``min_*_change``), or
  2. at least the minimum change above its usual level (median) while the forest calls the whole sample unusual (score below the cut-off).
"Usual" and "normal range" are LOAD-AWARE: they are taken from the training samples at about the current load (request rate within a
factor of ``LOAD_BAND``), because latency legitimately rises with load. This was found in a long healthy recording: at 3x traffic the
gateway's p95 went from 24 ms to 80-180 ms, and a single range over all loads called that a fault. When the history holds fewer than
``MIN_SAME_LOAD`` samples at about the current load:
  * at a LOWER load than ever learned, the samples at the lowest learned load are the reference: less load is no reason to be slower or to
    fail more, and a fault that slows a service also lowers its throughput (clients wait), so "no verdict" here would hide exactly those;
  * at a HIGHER load than ever learned, the detector gives NO verdict for the service (the reason is kept in ``AnomalyModels.unjudged``):
    more load can legitimately mean more latency, and the thresholds still apply.
Only HIGHER health values count: better-than-usual values are clipped to the median before scoring, and a change of the request rate alone
(more or less load) is never a fault - it only gives the forest context. Training data with open incidents or threshold breaches is left
out by the caller (``AnomalyMonitor``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np
from sklearn.ensemble import IsolationForest

from app.anomaly.features import FEATURES, HEALTH, LABELS, Vector
from app.schemas.system import AnomalyConfig

_HEALTH_IDX = [FEATURES.index(f) for f in HEALTH]
_RATE_IDX = FEATURES.index("request_rate")
LOAD_BAND = 1.5  # a training sample is "at about the same load" when its request rate is within this factor of the current one
MIN_SAME_LOAD = 30  # fewer samples at about the current load (2.5 min at a 5 s interval): no verdict


def _transform(raw: np.ndarray) -> np.ndarray:
    """Latency and request rate span orders of magnitude: the forest sees their logarithm (the 5xx share is already a 0..1 ratio)."""
    out = raw.astype(float).copy()
    out[:, 1] = np.log10(np.maximum(out[:, 1], 1e-3))
    out[:, 2] = np.log10(np.maximum(out[:, 2], 1e-3))
    return out


@dataclass
class ServiceModel:
    forest: IsolationForest
    cutoff: float  # a score_samples value below this is unusual
    median: np.ndarray  # raw feature medians of the training data
    upper: np.ndarray  # raw upper fences Q3 + 3 IQR (robust: a few unnoticed faults in the history do not move it)
    clip: np.ndarray  # transformed medians (the floor of the health features)
    samples: int
    raw: np.ndarray  # the training samples (for the load-aware usual level and range)


@dataclass
class Verdict:
    service: str
    score: float
    cutoff: float
    unusual: bool  # the forest's call on the sample as a whole
    anomalous: bool  # the finding (see the module docstring)
    values: dict[str, float]
    usual: dict[str, float]
    reasons: list[str] = field(default_factory=list)
    by: list[str] = field(default_factory=list)  # "range" and/or "forest": which learned part found it
    normal_up_to: dict[str, float] = field(default_factory=dict)  # per health feature: above this it is outside the learned normal range
    basis: str = ""  # which history the range comes from ("at this load", "at its lowest learned load", "over all loads")

    def symptom(self) -> str:
        return f"{SYMPTOM_PREFIX} ({' + '.join(BY_LABEL[b] for b in self.by)}; Isolation Forest score {self.score:.3f}, cut-off {self.cutoff:.3f}): {'; '.join(self.reasons)}"

    def as_dict(self) -> dict[str, Any]:
        return {"service": self.service, "score": round(self.score, 4), "cutoff": round(self.cutoff, 4), "unusual": self.unusual, "anomalous": self.anomalous,
                "by": self.by, "values": {k: round(v, 4) for k, v in self.values.items()}, "usual": {k: round(v, 4) for k, v in self.usual.items()},
                "reasons": self.reasons, "normal_up_to": {k: round(v, 4) for k, v in self.normal_up_to.items()}, "basis": self.basis}


BY_LABEL = {"range": "outside the learned normal range", "forest": "unusual combination"}
SYMPTOM_PREFIX = "learned anomaly"  # every incident symptom from the learned detector starts with this


def is_anomaly_symptom(symptom: str) -> bool:
    """Was this incident symptom ("<service>: learned anomaly (...): ...") raised by the learned detector (not by a threshold)?"""
    return symptom.split(": ", 1)[-1].startswith(SYMPTOM_PREFIX + " (")


def _upper_fence(raw: np.ndarray) -> np.ndarray:
    q1, q3 = np.percentile(raw, [25, 75], axis=0)
    return q3 + 3.0 * (q3 - q1)


class Persistence:
    """Which services have been anomalous for ``need`` judged cycles in a row (a finding must outlast a burst, see ``min_duration_s``)."""

    def __init__(self, need: int) -> None:
        self.need = max(1, need)
        self.streak: dict[str, int] = {}

    def update(self, anomalous: set[str]) -> set[str]:
        self.streak = {s: self.streak.get(s, 0) + 1 for s in anomalous}  # a service not anomalous in this cycle starts again from zero
        return {s for s, n in self.streak.items() if n >= self.need}


def persist_checks(min_duration_s: float | None, window_s: float, interval_s: float) -> int:
    """Cycles in a row that cover more than ``min_duration_s`` (default: the metric window, which a burst leaves after one window length)."""
    duration = window_s if min_duration_s is None else min_duration_s
    return int(duration // interval_s) + 1


def _fmt(feature: str, v: float) -> str:
    if feature == "error_ratio":
        return f"{v:.0%}"
    if feature == "p95_latency_s":
        return f"{v * 1000:.0f} ms" if v < 1 else f"{v:.2f} s"
    return f"{v:.1f}/s"


class AnomalyModels:
    """Fitted models of one system (pure: no I/O)."""

    def __init__(self, cfg: AnomalyConfig, seed: int = 0) -> None:
        self.cfg = cfg
        self.seed = seed
        self.models: dict[str, ServiceModel] = {}
        self.notes: dict[str, str] = {}  # service -> why it has no model
        self.unjudged: dict[str, str] = {}  # service -> why the latest score() gave it no verdict (a load not seen in training)
        self.load_aware = True  # False only for the measurement scripts' comparison: one range over all loads, as the first version

    def fit(self, samples: dict[str, list[Vector]]) -> None:
        models: dict[str, ServiceModel] = {}
        notes: dict[str, str] = {}
        for service, vecs in samples.items():
            if len(vecs) < self.cfg.min_train_samples:
                notes[service] = f"insufficient healthy history: {len(vecs)} samples (needs {self.cfg.min_train_samples})"
                continue
            raw = np.asarray(vecs, dtype=float)
            x = _transform(raw)
            clip = np.median(x, axis=0)
            x[:, _HEALTH_IDX] = np.maximum(x[:, _HEALTH_IDX], clip[_HEALTH_IDX])
            forest = IsolationForest(n_estimators=self.cfg.n_estimators, max_samples=min(256, len(x)), random_state=self.seed)
            forest.fit(x)
            scores = forest.score_samples(x)
            models[service] = ServiceModel(forest, float(np.quantile(scores, self.cfg.contamination)), np.median(raw, axis=0),
                                           _upper_fence(raw), clip, len(x), raw)
        self.models, self.notes = models, notes

    def _floor(self, feature: str) -> float:
        return self.cfg.min_error_ratio_change if feature == "error_ratio" else self.cfg.min_latency_change_s

    @staticmethod
    def same_load(m: ServiceModel, rate: float) -> tuple[np.ndarray, np.ndarray, str] | None:
        """(usual level, upper fence, which load they are from) of the training samples at about this request rate. Below every learned
        load: the samples at the lowest learned load. None at a load above what was learned (too few samples near it)."""
        rates = m.raw[:, _RATE_IDX]
        near = m.raw[(rates >= rate / LOAD_BAND) & (rates <= rate * LOAD_BAND)]
        if len(near) >= MIN_SAME_LOAD:
            return np.median(near, axis=0), _upper_fence(near), "at this load"
        low = np.sort(rates)[MIN_SAME_LOAD - 1] if len(rates) >= MIN_SAME_LOAD else None
        if low is None or rate > low:
            return None
        lowest = m.raw[rates <= low * LOAD_BAND]
        return np.median(lowest, axis=0), _upper_fence(lowest), "at its lowest learned load"

    def score(self, vectors: dict[str, Vector]) -> dict[str, Verdict]:
        out: dict[str, Verdict] = {}
        self.unjudged = {}
        for service, vec in vectors.items():
            m = self.models.get(service)
            if m is None:
                continue
            local = self.same_load(m, vec[_RATE_IDX]) if self.load_aware else (m.median, m.upper, "over all loads")
            if local is None:
                seen = m.raw[:, _RATE_IDX]
                self.unjudged[service] = (f"{_fmt('request_rate', vec[_RATE_IDX])} is above every load seen often enough in the healthy history "
                                          f"(learned {_fmt('request_rate', float(seen.min()))} to {_fmt('request_rate', float(seen.max()))}): "
                                          "no verdict, the thresholds still apply")
                continue
            median, upper, which = local
            raw = np.asarray([vec], dtype=float)
            x = _transform(raw)
            x[:, _HEALTH_IDX] = np.maximum(x[:, _HEALTH_IDX], m.clip[_HEALTH_IDX])
            score = float(m.forest.score_samples(x)[0])
            unusual = score < m.cutoff
            reasons: list[str] = []
            by: set[str] = set()
            for f in HEALTH:
                i = FEATURES.index(f)
                v, floor = vec[i], self._floor(f)
                if v > upper[i] + floor:
                    by.add("range")
                elif unusual and v > median[i] + floor:
                    by.add("forest")
                else:
                    continue
                reasons.append(f"{LABELS[f]} {_fmt(f, v)} (usual {_fmt(f, median[i])}, normal up to {_fmt(f, upper[i])} {which})")
            if reasons:
                reasons.append(f"at {_fmt('request_rate', vec[_RATE_IDX])}")
            limits = {f: float(upper[FEATURES.index(f)]) + self._floor(f) for f in HEALTH}
            out[service] = Verdict(service, score, m.cutoff, unusual, bool(by), dict(zip(FEATURES, vec)),
                                   dict(zip(FEATURES, (float(v) for v in median))), reasons, sorted(by), limits, which)
        return out
