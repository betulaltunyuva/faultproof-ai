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

    def symptom(self) -> str:
        return f"learned anomaly ({' + '.join(BY_LABEL[b] for b in self.by)}; Isolation Forest score {self.score:.3f}, cut-off {self.cutoff:.3f}): {'; '.join(self.reasons)}"

    def as_dict(self) -> dict[str, Any]:
        return {"service": self.service, "score": round(self.score, 4), "cutoff": round(self.cutoff, 4), "unusual": self.unusual, "anomalous": self.anomalous,
                "by": self.by, "values": {k: round(v, 4) for k, v in self.values.items()}, "usual": {k: round(v, 4) for k, v in self.usual.items()},
                "reasons": self.reasons}


BY_LABEL = {"range": "outside the learned normal range", "forest": "unusual combination"}


def _upper_fence(raw: np.ndarray) -> np.ndarray:
    q1, q3 = np.percentile(raw, [25, 75], axis=0)
    return q3 + 3.0 * (q3 - q1)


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
                                           _upper_fence(raw), clip, len(x))
        self.models, self.notes = models, notes

    def _floor(self, feature: str) -> float:
        return self.cfg.min_error_ratio_change if feature == "error_ratio" else self.cfg.min_latency_change_s

    def score(self, vectors: dict[str, Vector]) -> dict[str, Verdict]:
        out: dict[str, Verdict] = {}
        for service, vec in vectors.items():
            m = self.models.get(service)
            if m is None:
                continue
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
                if v > m.upper[i] + floor:
                    by.add("range")
                elif unusual and v > m.median[i] + floor:
                    by.add("forest")
                else:
                    continue
                reasons.append(f"{LABELS[f]} {_fmt(f, v)} (usual {_fmt(f, m.median[i])}, normal up to {_fmt(f, m.upper[i])})")
            if reasons:
                i = FEATURES.index("request_rate")
                reasons.append(f"at {_fmt('request_rate', vec[i])} (usual {_fmt('request_rate', m.median[i])})")
            out[service] = Verdict(service, score, m.cutoff, unusual, bool(by), dict(zip(FEATURES, vec)),
                                   dict(zip(FEATURES, (float(v) for v in m.median))), reasons, sorted(by))
        return out
