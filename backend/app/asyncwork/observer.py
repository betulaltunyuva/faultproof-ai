"""General-purpose observation adapter for queue + worker systems: reads the signals a system's ``async:`` section names from Prometheus."""

from __future__ import annotations

import re

import httpx

from app.asyncwork.model import AsyncSignals
from app.schemas.system import AsyncConfig, SystemConfig
from app.tools.prometheus import PrometheusClient, PrometheusError

_UNITS = {"s": 1, "m": 60, "h": 3600}


def window_seconds(window: str) -> float:
    m = re.fullmatch(r"(\d+)([smh])", window)
    return float(int(m.group(1)) * _UNITS[m.group(2)]) if m else 30.0


def _one(rows: list[tuple[dict[str, str], float]]) -> float | None:
    return rows[0][1] if rows else None


async def worker_health(http: httpx.AsyncClient, system: SystemConfig, cfg: AsyncConfig) -> str:
    """The worker's own health endpoint: a container that runs is not proof that it works, but one that does not answer is proof it does not."""
    svc = system.service(cfg.worker)
    if svc is None or svc.health_url is None:
        return "unknown"
    try:
        resp = await http.get(str(svc.health_url), timeout=3.0)
    except httpx.HTTPError:
        return "unreachable"
    return "healthy" if resp.status_code == 200 else "unhealthy"


async def queue_unreachable(prom: PrometheusClient, system: SystemConfig, cfg: AsyncConfig) -> bool:
    """Does any component report the queue as unreachable (dependency_up = 0)?"""
    if not cfg.queue:
        return False
    rows = await prom.query(f'dependency_up{{dependency="{cfg.queue}"}} == 0')
    return bool(rows)


async def collect_async(http: httpx.AsyncClient, system: SystemConfig, prom: PrometheusClient | None = None, health: str | None = None) -> AsyncSignals:
    """Measure the queue and the worker. A failed or missing query leaves that signal ``None`` and says so in ``notes``."""
    cfg = system.async_work
    if cfg is None:
        raise ValueError(f"system '{system.system_id}' has no 'async' section")
    prom = prom or PrometheusClient.for_system(http, system)
    w = cfg.window
    sel = f'{{service="{cfg.worker}"}}'
    m = cfg.metrics
    out = AsyncSignals(window_s=window_seconds(w), worker_state=health or await worker_health(http, system, cfg))  # type: ignore[arg-type]

    async def scalar(label: str, promql: str | None) -> float | None:
        if promql is None:
            out.notes.append(f"{label}: not exported by this system")
            return None
        try:
            return _one(await prom.query(promql))
        except PrometheusError as exc:
            out.notes.append(f"{label}: {exc}")
            return None

    out.queue_depth = await scalar("queue depth", f"max({m.queue_depth}{sel})" if m.queue_depth else None)
    out.oldest_pending_age_s = await scalar("oldest pending job", f"max({m.oldest_pending_age_s}{sel})" if m.oldest_pending_age_s else None)
    hb = await scalar("worker heartbeat", f"time() - max({m.heartbeat_ts}{sel})" if m.heartbeat_ts else None)
    out.heartbeat_age_s = None if hb is None else max(0.0, hb)
    ls = await scalar("last success", f"time() - max({m.last_success_ts}{sel})" if m.last_success_ts else None)
    out.last_success_age_s = None if ls is None else max(0.0, ls)
    if m.processed:
        rl = m.result_label
        out.completed = await scalar("completed jobs", f'sum(increase({m.processed}{{service="{cfg.worker}",{rl}="{m.done_value}"}}[{w}]))')
        out.failed = await scalar("failed jobs", f'sum(increase({m.processed}{{service="{cfg.worker}",{rl}="{m.failed_value}"}}[{w}]))')
    else:
        out.notes.append("completed/failed jobs: not exported by this system")
    out.retried = await scalar("retried jobs", f"sum(increase({m.retried}{sel}[{w}]))" if m.retried else None)
    if m.job_method:
        out.duration_p95_s = await scalar(
            "job duration",
            f'histogram_quantile(0.95, sum by (le) (rate(http_request_duration_seconds_bucket{{service="{cfg.worker}",method="{m.job_method}"}}[{w}])))',
        )
    growth = await scalar("backlog growth", f"deriv({m.queue_depth}{sel}[{w}]) * 60" if m.queue_depth else None)
    out.backlog_growth_per_min = growth
    if out.completed is not None:
        out.throughput_per_s = out.completed / out.window_s
    try:
        out.queue_unreachable = await queue_unreachable(prom, system, cfg)
    except PrometheusError as exc:
        out.notes.append(f"queue reachability: {exc}")
    return out
