"""Read-only time series from Prometheus for the dashboard charts (range queries)."""

from __future__ import annotations

import math
import time

import httpx
from pydantic import BaseModel

from app.schemas.system import SystemConfig
from app.tools.prometheus import PrometheusError, scope_promql


class SeriesPoint(BaseModel):
    t: float  # unix seconds
    error_rate: float | None = None  # 5xx fraction, 0..1
    p95_latency_s: float | None = None


class ServiceHistory(BaseModel):
    service_id: str
    points: list[SeriesPoint]


class MetricsHistory(BaseModel):
    system_id: str
    minutes: int
    step_s: int
    window: str
    services: list[ServiceHistory]


async def _range_query(
    http: httpx.AsyncClient, base_url: str, promql: str, start: float, end: float, step_s: int
) -> dict[str, dict[float, float]]:
    """Run a range query; returns ``{service: {timestamp: value}}`` (NaN/Inf samples dropped)."""
    try:
        resp = await http.get(
            f"{base_url.rstrip('/')}/api/v1/query_range",
            params={"query": promql, "start": start, "end": end, "step": step_s},
        )
        resp.raise_for_status()
        body = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise PrometheusError(f"prometheus range query failed: {type(exc).__name__}") from exc
    if body.get("status") != "success":
        raise PrometheusError(f"prometheus returned status {body.get('status')!r}")
    out: dict[str, dict[float, float]] = {}
    for item in body["data"]["result"]:
        service = item["metric"].get("service")
        if not service:
            continue
        series = out.setdefault(service, {})
        for ts, raw in item["values"]:
            value = float(raw)
            if math.isfinite(value):
                series[float(ts)] = value
    return out


async def fetch_history(
    http: httpx.AsyncClient, system: SystemConfig, minutes: int, step_s: int
) -> MetricsHistory:
    """Error rate and p95 latency per service of ``system``; the Prometheus URL comes from its YAML."""
    if system.prometheus_url is None:
        raise ValueError("system has no prometheus_url")
    base = str(system.prometheus_url)
    window = system.monitoring.window if system.monitoring else "30s"
    end = time.time()
    start = end - minutes * 60
    label = system.prometheus_system_label
    scope = (lambda q: scope_promql(q, label, system.system_id)) if label else (lambda q: q)  # a shared Prometheus holds other systems' series too
    errors = await _range_query(
        http,
        base,
        scope(
            f'(sum by (service) (rate(http_requests_total{{status=~"5.."}}[{window}]))'
            f" or sum by (service) (rate(http_requests_total[{window}])) * 0)"  # no 5xx series = 0 errors, not a gap
            f" / sum by (service) (rate(http_requests_total[{window}]))"
        ),
        start,
        end,
        step_s,
    )
    p95 = await _range_query(
        http,
        base,
        scope("histogram_quantile(0.95, sum by (service, le) " f"(rate(http_request_duration_seconds_bucket[{window}])))"),
        start,
        end,
        step_s,
    )
    services: list[ServiceHistory] = []
    for svc in system.services:
        e, p = errors.get(svc.id, {}), p95.get(svc.id, {})
        if not e and not p:
            continue  # e.g. a datastore that exports no HTTP metrics
        points = [
            SeriesPoint(t=t, error_rate=e.get(t), p95_latency_s=p.get(t)) for t in sorted(set(e) | set(p))
        ]
        services.append(ServiceHistory(service_id=svc.id, points=points))
    return MetricsHistory(system_id=system.system_id, minutes=minutes, step_s=step_s, window=window, services=services)
