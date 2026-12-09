"""Keeps the anomaly models of one system trained from its own healthy history and judges every monitoring cycle with them.

Training data = the last ``train_lookback_s`` of Prometheus history, minus
  * the newest ``exclude_recent_s`` (a fault that is just starting must not be learned as normal),
  * every period with an incident (from a little before it was detected - the confirmation delay - until it was resolved),
  * every sample the thresholds already call faulty.
A training failure (Prometheus down) keeps the previous models; without models there is simply no verdict.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

from app.anomaly.detector import AnomalyModels, Verdict
from app.anomaly.features import Vector, collect_history, snapshot_vectors, window_seconds
from app.schemas.system import SystemConfig
from app.tools.metrics import MetricsSnapshot
from app.tools.prometheus import PrometheusError

log = logging.getLogger("faultproof.anomaly")

RETRY_AFTER_FAILURE_S = 60.0


def incident_periods(repo, system_id: str, now: float) -> list[tuple[float, float]]:
    """(detected, resolved-or-now) of the system's incidents, as unix times."""
    out = []
    for inc in repo.list(system_id, limit=500):
        start = datetime.fromisoformat(inc.detected_at).timestamp()
        end = datetime.fromisoformat(inc.resolved_at).timestamp() if inc.resolved_at else now
        out.append((start, end))
    return out


def healthy_training_set(system: SystemConfig, samples: dict[str, list[tuple[float, Vector]]], periods: list[tuple[float, float]], until: float) -> dict[str, list[Vector]]:
    """Drop the samples that are not known-healthy (see the module docstring)."""
    mon = system.monitoring
    assert mon is not None
    w = window_seconds(mon.window)
    lead = w + mon.confirm_checks * mon.interval_s  # an incident is detected this long after its fault became visible
    bad = [(s - lead, e + w) for s, e in periods]
    out: dict[str, list[Vector]] = {}
    for service, pts in samples.items():
        keep = []
        for t, v in pts:
            if t > until or any(a <= t <= b for a, b in bad):
                continue
            if v[0] > mon.error_rate_threshold or (mon.p95_latency_s is not None and v[1] > mon.p95_latency_s):
                continue
            keep.append(v)
        out[service] = keep
    return out


class AnomalyMonitor:
    def __init__(self, system: SystemConfig, prom, periods: Callable[[float], list[tuple[float, float]]], clock: Callable[[], float] = time.time) -> None:
        assert system.monitoring is not None
        self.system = system
        self.mon = system.monitoring
        self.cfg = system.monitoring.anomaly
        self._prom = prom
        self._periods = periods
        self._clock = clock
        self.models = AnomalyModels(self.cfg)
        self.trained_at: float | None = None
        self.trained_samples: dict[str, int] = {}
        self.last_attempt: float | None = None
        self.last_error: str | None = None
        self.last_verdicts: dict[str, Verdict] = {}
        self.last_scored_at: float | None = None

    def _due(self, now: float) -> bool:
        if self.last_attempt is None:
            return True
        if self.last_error is not None:
            return now - self.last_attempt >= RETRY_AFTER_FAILURE_S
        if not self.models.models:  # not enough history yet: try again soon, not after the full retrain period
            return now - self.last_attempt >= max(self.mon.interval_s * 6, 30.0)
        return now - self.last_attempt >= self.cfg.retrain_s

    async def train(self, now: float | None = None) -> None:
        now = self._clock() if now is None else now
        self.last_attempt = now
        step = self.cfg.step_s or self.mon.interval_s
        try:
            hist = await collect_history(self._prom, self.system, self.mon, now - self.cfg.train_lookback_s, now, step)
        except PrometheusError as exc:
            self.last_error = str(exc)
            log.warning("%s: anomaly training skipped: %s", self.system.system_id, exc)
            return
        data = healthy_training_set(self.system, hist.samples, self._periods(now), now - self.cfg.exclude_recent_s)
        models = AnomalyModels(self.cfg)
        await asyncio.to_thread(models.fit, data)
        self.models = models
        self.trained_at = now
        self.trained_samples = {s: len(v) for s, v in data.items()}
        self.last_error = None

    async def findings(self, metrics: MetricsSnapshot | None) -> dict[str, list[str]]:
        """Train when due, then judge the current snapshot. Returns findings only when ``detect`` is on (shadow mode records the verdicts)."""
        now = self._clock()
        if self._due(now):
            await self.train(now)
        if metrics is None:
            return {}
        self.last_verdicts = self.models.score(snapshot_vectors(self.system, self.mon, metrics))
        self.last_scored_at = now
        if not self.cfg.detect:
            return {}
        return {s: [v.symptom()] for s, v in self.last_verdicts.items() if v.anomalous}

    def status(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "detect": self.cfg.detect,
            "trained_at": self.trained_at,
            "training_samples": self.trained_samples,
            "services_with_model": sorted(self.models.models),
            "no_model": self.models.notes,
            "last_error": self.last_error,
            "scored_at": self.last_scored_at,
            "verdicts": [v.as_dict() for v in self.last_verdicts.values()],
            "config": self.cfg.model_dump(),
        }
