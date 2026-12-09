"""The feature vector the anomaly models see: per service, its 5xx share, p95 latency and request rate over the monitoring window.

Training reads the history (Prometheus range queries) and scoring reads the snapshot the Monitoring Agent already collected, both with the SAME
PromQL (``app.tools.metrics.request_queries``), so a model is never scored on numbers computed differently from the ones it learned.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.schemas.system import MonitoringConfig, SystemConfig
from app.tools.metrics import MetricsSnapshot, request_queries

FEATURES = ("error_ratio", "p95_latency_s", "request_rate")
LABELS = {"error_ratio": "5xx share", "p95_latency_s": "p95 latency", "request_rate": "request rate"}
HEALTH = ("error_ratio", "p95_latency_s")  # higher is worse; the request rate is context (a load change alone is not a fault)

Vector = tuple[float, float, float]


def window_seconds(window: str) -> float:
    return float(int(window[:-1]) * {"s": 1, "m": 60, "h": 3600}[window[-1]])


def to_vector(requests: float, errors: float, p95: float | None, window_s: float, min_requests: int) -> Vector | None:
    """None when the sample cannot be judged: too little traffic for a rate, or no latency measured."""
    if requests < min_requests or p95 is None:
        return None
    return (min(1.0, max(0.0, errors / requests)), max(0.0, p95), requests / window_s)


def snapshot_vectors(system: SystemConfig, cfg: MonitoringConfig, metrics: MetricsSnapshot) -> dict[str, Vector]:
    """Feature vectors of the current monitoring cycle (services with too little traffic are left out, as for the thresholds)."""
    known = {s.id for s in system.services}
    w = window_seconds(cfg.window)
    out: dict[str, Vector] = {}
    for service, total in metrics.requests.items():
        if service not in known:
            continue
        vec = to_vector(total, metrics.errors_5xx.get(service, 0.0), metrics.p95_latency_s.get(service), w, cfg.min_requests)
        if vec is not None:
            out[service] = vec
    return out


@dataclass
class History:
    """Per service: timestamps and feature vectors, in time order."""

    samples: dict[str, list[tuple[float, Vector]]]

    def count(self, service: str) -> int:
        return len(self.samples.get(service, []))


async def collect_history(prom, system: SystemConfig, cfg: MonitoringConfig, start: float, end: float, step_s: float) -> History:
    """Range-read the three signals and join them on their (shared) timestamps. Raises PrometheusError."""
    q = request_queries(cfg.window)
    rows = {name: await prom.query_range(promql, start, end, step_s) for name, promql in q.items()}
    known = {s.id for s in system.services}

    def by_service(name: str) -> dict[str, dict[float, float]]:
        out: dict[str, dict[float, float]] = {}
        for labels, pts in rows[name]:
            svc = labels.get("service")
            if svc in known:
                out.setdefault(svc, {}).update(pts)
        return out

    req, err, p95 = by_service("requests"), by_service("errors"), by_service("p95")
    w = window_seconds(cfg.window)
    samples: dict[str, list[tuple[float, Vector]]] = {}
    for svc, points in req.items():
        for t in sorted(points):
            vec = to_vector(points[t], err.get(svc, {}).get(t, 0.0), p95.get(svc, {}).get(t), w, cfg.min_requests)
            if vec is not None:
                samples.setdefault(svc, []).append((t, vec))
    return History(samples)
