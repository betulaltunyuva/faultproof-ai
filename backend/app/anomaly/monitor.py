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

from app.anomaly.detector import AnomalyModels, Persistence, Verdict, persist_checks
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
        self.persistence = Persistence(persist_checks(self.cfg.min_duration_s, window_seconds(self.mon.window), self.mon.interval_s))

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
            self.persistence.update(set())  # not judged is not anomalous: the streak starts again
            return {}
        self.last_verdicts = self.models.score(snapshot_vectors(self.system, self.mon, metrics))
        self.last_scored_at = now
        lasting = self.persistence.update({s for s, v in self.last_verdicts.items() if v.anomalous})
        if not self.cfg.detect:
            return {}
        return {s: [self.last_verdicts[s].symptom()] for s in sorted(lasting)}

    async def judge_now(self) -> dict[str, Verdict]:
        """Fresh verdicts from the current models, without training (for Diagnosis and Verification). Raises PrometheusError."""
        from app.tools.metrics import collect_metrics

        metrics = await collect_metrics(self._prom, self.mon.window)
        return self.models.score(snapshot_vectors(self.system, self.mon, metrics))

    @property
    def deciding(self) -> bool:
        """The learned detector's verdict counts (``detect`` on and trained models): only then may Diagnosis and Verification rely on it."""
        return self.cfg.detect and bool(self.models.models)

    def not_ready_reason(self, services: list[str]) -> str | None:
        """Why the learned detector cannot find a fault on ``services`` right now (None: it can). For the Chaos Lab and the dashboard."""
        if not self.cfg.detect:
            return "the learned anomaly detection runs in shadow mode for this system (monitoring.anomaly.detect: false): it opens no incident"
        missing = [s for s in services if s not in self.models.models]
        if not missing:
            return None
        lookback_min = self.cfg.train_lookback_s / 60
        have = max((self.trained_samples.get(s, 0) for s in missing), default=0)
        return (
            f"the learned anomaly detection has no model for {', '.join(missing)} yet: it learns from the system's own healthy history "
            f"(at least {self.cfg.min_train_samples} healthy samples per service in the last {lookback_min:.0f} min; {have} so far). "
            "Keep normal traffic running (scripts/traffic.py) and try again"
        )

    def status(self) -> dict[str, Any]:
        return {
            "enabled": True,
            "detect": self.cfg.detect,
            "trained_at": self.trained_at,
            "training_samples": self.trained_samples,
            "services_with_model": sorted(self.models.models),
            "no_model": self.models.notes,
            "no_verdict": self.models.unjudged,  # services the latest cycle did not judge (a load above the healthy history)
            "anomalous_for_checks": self.persistence.streak,  # a finding needs `checks_needed` in a row
            "checks_needed": self.persistence.need,
            "last_error": self.last_error,
            "scored_at": self.last_scored_at,
            "verdicts": [v.as_dict() for v in self.last_verdicts.values()],
            "config": self.cfg.model_dump(),
        }
