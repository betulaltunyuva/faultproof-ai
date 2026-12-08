"""Which time series the predictive layer reads, and how: a catalogue of generic metrics, built from the system YAML.

Only metrics a system really exports are used: a query that returns nothing yields an empty series with a note ("not measured"), never a zero.
Every sample keeps its Prometheus timestamp.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.predictive.model import Direction, Point, Series
from app.schemas.system import PredictiveConfig, SystemConfig
from app.tools.prometheus import PrometheusError


@dataclass
class MetricSpec:
    name: str
    label: str
    unit: str
    direction: Direction
    promql: str  # one series per ``service`` label
    kind: str  # the kind of degradation when it moves in the bad direction
    threshold: float | None = None
    services: tuple[str, ...] = ()  # empty = every service the query returns
    floor: float = 0.0  # smallest believable spread (keeps a flat series from producing huge z-scores)
    min_level: float = 0.0  # a current value below this is too small to matter however it moved (e.g. 0.5 % errors)


def build_catalog(system: SystemConfig, cfg: PredictiveConfig) -> list[MetricSpec]:
    w = cfg.rate_window
    mon = system.monitoring
    http = [s.id for s in system.services if s.kind in ("http", "worker")]
    specs: list[MetricSpec] = []

    # Request metrics the shared HTTP instrumentation exports
    err_thr = mon.error_rate_threshold if mon else None
    specs.append(MetricSpec(
        "error_rate", "Error rate (5xx share)", "ratio", "up_bad",
        f'(sum by (service) (rate(http_requests_total{{status=~"5.."}}[{w}])) or sum by (service) (rate(http_requests_total[{w}])) * 0)'
        f" / sum by (service) (rate(http_requests_total[{w}]))",
        "rising_error_rate", threshold=err_thr, floor=0.01, min_level=0.02))
    specs.append(MetricSpec(
        "p95_latency", "p95 latency", "s", "up_bad",
        f"histogram_quantile(0.95, sum by (service, le) (rate(http_request_duration_seconds_bucket[{w}])))",
        "rising_latency", threshold=mon.p95_latency_s if mon else None, floor=0.02, min_level=0.05))
    specs.append(MetricSpec(
        "throughput", "Request throughput", "req/s", "down_bad", f"sum by (service) (rate(http_requests_total[{w}]))",
        "throughput_drop", floor=0.05))
    # Error-budget consumption (burn rate against the availability objective)
    if system.slo is not None and system.slo.enabled:
        by_allowed: dict[float, list[str]] = {}
        for svc in http:  # one query per distinct availability target (services usually share it)
            targets = system.slo_targets(svc)
            if targets is not None and targets.availability is not None and targets.availability < 1:
                by_allowed.setdefault(round(1.0 - targets.availability, 6), []).append(svc)
        for allowed, svcs in by_allowed.items():
            specs.append(MetricSpec(
                "slo_burn", "SLO error-budget burn", "x budget", "up_bad",
                f'((sum by (service) (rate(http_requests_total{{status=~"5.."}}[{w}])) or sum by (service) (rate(http_requests_total[{w}])) * 0) / sum by (service) (rate(http_requests_total[{w}]))) / {allowed}',
                "slo_budget_burn", threshold=1.0, services=tuple(svcs), floor=0.05, min_level=0.1))
        # one SLO latency target per service is judged through the p95 metric itself (threshold override below)
    # Resource metrics (only when the services export them)
    specs.append(MetricSpec("memory", "Memory (resident)", "bytes", "up_bad", "process_resident_memory_bytes", "memory_growth", floor=1e6))
    specs.append(MetricSpec("cpu", "CPU usage", "cores", "up_bad", f"rate(process_cpu_seconds_total[{w}])", "cpu_growth", floor=0.01, min_level=0.05))

    # Queue + worker metrics named by the system's async section
    a = system.async_work
    if a is not None and a.enabled:
        m = a.metrics
        sel = f'{{service="{a.worker}"}}'
        if m.queue_depth:
            specs.append(MetricSpec("queue_depth", "Queue depth", "jobs", "up_bad", f"max by (service) ({m.queue_depth}{sel})", "queue_growth",
                                    threshold=float(a.thresholds.min_backlog) * 3, services=(a.worker,), floor=1.0, min_level=float(a.thresholds.min_backlog) / 2))
            specs.append(MetricSpec("backlog_growth", "Backlog growth", "jobs/min", "up_bad", f"max by (service) (deriv({m.queue_depth}{sel}[{max(int(_secs(w)), 30)}s])) * 60", "queue_growth",
                                    services=(a.worker,), floor=0.5, min_level=1.0))
        if m.heartbeat_ts:
            specs.append(MetricSpec("heartbeat_age", "Worker heartbeat age", "s", "up_bad", f"max by (service) (time() - {m.heartbeat_ts}{sel})", "heartbeat_aging",
                                    threshold=a.thresholds.heartbeat_max_age_s, services=(a.worker,), floor=0.5))
        if m.processed:
            rl = m.result_label
            done = f'sum by (service) (rate({m.processed}{{service="{a.worker}",{rl}="{m.done_value}"}}[{w}]))'
            fail = f'sum by (service) (rate({m.processed}{{service="{a.worker}",{rl}="{m.failed_value}"}}[{w}]))'
            specs.append(MetricSpec("job_throughput", "Jobs completed per second", "jobs/s", "down_bad", done, "throughput_drop", services=(a.worker,), floor=0.02))
            specs.append(MetricSpec("completion_rate", "Successful job completion rate", "ratio", "down_bad", f"{done} / ({done} + ({fail} or {done} * 0))", "completion_drop",
                                    threshold=1.0 - a.thresholds.failure_ratio, services=(a.worker,), floor=0.02))
        if m.retried and m.processed:
            rl = m.result_label
            tot = f'sum by (service) (rate({m.processed}{{service="{a.worker}"}}[{w}]))'
            specs.append(MetricSpec("retry_rate", "Retry share of attempts", "ratio", "up_bad", f'sum by (service) (rate({m.retried}{sel}[{w}])) / {tot}', "retry_growth",
                                    threshold=a.thresholds.retry_ratio, services=(a.worker,), floor=0.02, min_level=0.02))
        if m.job_method:
            specs.append(MetricSpec("job_duration_p95", "Job processing duration p95", "s", "up_bad",
                                    f'histogram_quantile(0.95, sum by (service, le) (rate(http_request_duration_seconds_bucket{{service="{a.worker}",method="{m.job_method}"}}[{w}])))',
                                    "slow_processing", threshold=a.thresholds.slow_p95_s, services=(a.worker,), floor=0.02, min_level=0.05))
    for extra in cfg.extra_metrics:
        specs.append(MetricSpec(extra.name, extra.name.replace("_", " "), extra.unit, extra.direction, extra.promql, extra.kind,
                                threshold=extra.threshold, services=tuple(extra.services), floor=extra.floor, min_level=extra.min_level))
    if cfg.metrics:
        specs = [s for s in specs if s.name in cfg.metrics or s.name in {e.name for e in cfg.extra_metrics}]
    # SLO latency targets override the monitoring threshold for p95
    out: list[MetricSpec] = []
    for s in specs:
        out.append(s)
    return out


def _secs(w: str) -> float:
    return float({"s": 1, "m": 60, "h": 3600}[w[-1]] * int(w[:-1]))


def threshold_for(system: SystemConfig, spec: MetricSpec, service: str) -> float | None:
    """The limit a service is judged against: its SLO target when it has one (per-service overrides included), else the monitoring threshold."""
    if spec.name == "p95_latency":
        t = system.slo_targets(service)
        if t is not None and t.p95_latency_s is not None:
            return t.p95_latency_s
    if spec.name == "error_rate":
        t = system.slo_targets(service)
        if t is not None and t.availability is not None and t.availability < 1:
            return min(spec.threshold, 1.0 - t.availability) if spec.threshold is not None else 1.0 - t.availability
    return spec.threshold


async def collect_series(prom, system: SystemConfig, cfg: PredictiveConfig, now: float, catalog: list[MetricSpec] | None = None) -> tuple[list[Series], dict[str, str]]:
    """Range-query every catalogue metric over ``[now - lookback, now]``. Returns the series and per-metric problems (never an exception per metric)."""
    catalog = catalog if catalog is not None else build_catalog(system, cfg)
    start = now - cfg.lookback_s
    known = {s.id for s in system.services}
    series: list[Series] = []
    problems: dict[str, str] = {}
    for spec in catalog:
        try:
            rows = await prom.query_range(spec.promql, start, now, cfg.step_s)
        except PrometheusError as exc:
            problems[spec.name] = str(exc)
            continue
        seen: set[str] = set()
        for labels, pts in rows:
            service = labels.get("service")
            if not service or service not in known or (spec.services and service not in spec.services):
                continue
            seen.add(service)
            series.append(Series(service=service, metric=spec.name, unit=spec.unit, direction=spec.direction, threshold=threshold_for(system, spec, service),
                                 points=[Point(t=t, v=v) for t, v in sorted(pts)]))
        for service in spec.services:  # a metric that was expected for a service but returned nothing: say so
            if service not in seen and service in known:
                series.append(Series(service=service, metric=spec.name, unit=spec.unit, direction=spec.direction, threshold=threshold_for(system, spec, service), note="no samples returned (not exported or not yet scraped)"))
    return series, problems
