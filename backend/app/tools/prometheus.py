"""Minimal Prometheus HTTP API client (instant queries only)."""

from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING

import httpx

if TYPE_CHECKING:
    from app.schemas.system import SystemConfig

# The metric names the demo systems export. Several systems may use the same service ids ("api", "worker") and be scraped by ONE Prometheus;
# the scrape config then labels every target with its system, and a system's queries must only see its own series.
SCOPED_METRICS = ("http_requests_total", "http_request_duration_seconds_bucket", "dependency_up", "process_resident_memory_bytes", "process_cpu_seconds_total")


def scope_promql(promql: str, label: str | None, value: str, extra: tuple[str, ...] = ()) -> str:
    """Restrict every selector of a known metric to ``{label="value"}`` (no-op without a label)."""
    if not label:
        return promql
    matcher = f'{label}="{value.replace(chr(92), chr(92) * 2).replace(chr(34), chr(92) + chr(34))}"'
    for name in (*SCOPED_METRICS, *extra):
        promql = re.sub(rf"\b{name}\{{", f"{name}{{{matcher},", promql)
        promql = re.sub(rf"\b{name}\b(?![{{\w])", f"{name}{{{matcher}}}", promql)
    return promql.replace(",}", "}")


from app.reliability.runtime import DEPS, beat


class PrometheusError(RuntimeError):
    pass


class PrometheusClient:
    def __init__(self, client: httpx.AsyncClient, base_url: str, scope: tuple[str, str] | None = None, extra_metrics: tuple[str, ...] = ()) -> None:
        self._client = client
        self._base_url = base_url.rstrip("/")
        self._scope = scope  # (label, value) every query is restricted to
        self._extra = extra_metrics  # further metric names of this system that the scope applies to

    @classmethod
    def for_system(cls, client: httpx.AsyncClient, system: "SystemConfig") -> "PrometheusClient":
        label = system.prometheus_system_label
        extra: tuple[str, ...] = ()
        if system.analysis.resources:  # the system's own resource metrics belong to the same scope
            extra += tuple(dict.fromkeys(m for r in system.analysis.resources for m in (r.used, r.limit) if re.fullmatch(r"[A-Za-z_:][A-Za-z0-9_:]*", m)))
        if system.async_work is not None:  # the system's own queue/worker metrics belong to the same scope
            skip = {"result_label", "done_value", "failed_value", "job_method"}
            extra += tuple(v for k, v in system.async_work.metrics.model_dump().items() if k not in skip and v)
        return cls(client, str(system.prometheus_url), (label, system.system_id) if label else None, extra)

    def scoped(self, promql: str) -> str:
        return scope_promql(promql, *self._scope, extra=self._extra) if self._scope else promql

    async def query(self, promql: str) -> list[tuple[dict[str, str], float]]:
        """Run an instant query; returns ``(labels, value)`` pairs, dropping NaN/Inf samples."""
        if not DEPS.allow("prometheus"):  # a dependency that keeps failing is not hammered; older data is never substituted
            raise PrometheusError(f"prometheus circuit breaker is open (last successful read: {DEPS.last_ok('prometheus') or 'never'})")
        try:
            resp = await self._client.get(f"{self._base_url}/api/v1/query", params={"query": self.scoped(promql)})
            resp.raise_for_status()
            body = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            DEPS.failure("prometheus", type(exc).__name__)
            raise PrometheusError(f"prometheus query failed: {type(exc).__name__} (last successful read: {DEPS.last_ok('prometheus') or 'never'})") from exc
        if body.get("status") != "success":
            DEPS.failure("prometheus", "bad_status")
            raise PrometheusError(f"prometheus returned status {body.get('status')!r}")
        DEPS.success("prometheus")
        beat()

        samples: list[tuple[dict[str, str], float]] = []
        for item in body["data"]["result"]:
            value = float(item["value"][1])
            if math.isfinite(value):
                samples.append((item["metric"], value))
        return samples


    async def query_range(self, promql: str, start: float, end: float, step_s: float) -> list[tuple[dict[str, str], list[tuple[float, float]]]]:
        """Run a range query (read-only); returns ``(labels, [(unix_ts, value), ...])`` with the Prometheus timestamps kept. NaN/Inf samples are dropped (a gap, never a zero)."""
        if not DEPS.allow("prometheus"):
            raise PrometheusError(f"prometheus circuit breaker is open (last successful read: {DEPS.last_ok('prometheus') or 'never'})")
        try:
            resp = await self._client.get(f"{self._base_url}/api/v1/query_range", params={"query": self.scoped(promql), "start": start, "end": end, "step": step_s})
            resp.raise_for_status()
            body = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            DEPS.failure("prometheus", type(exc).__name__)
            raise PrometheusError(f"prometheus range query failed: {type(exc).__name__} (last successful read: {DEPS.last_ok('prometheus') or 'never'})") from exc
        if body.get("status") != "success":
            DEPS.failure("prometheus", "bad_status")
            raise PrometheusError(f"prometheus returned status {body.get('status')!r}")
        DEPS.success("prometheus")
        beat()
        out: list[tuple[dict[str, str], list[tuple[float, float]]]] = []
        for item in body["data"]["result"]:
            points = [(float(ts), float(raw)) for ts, raw in item.get("values", []) if math.isfinite(float(raw))]
            out.append((item["metric"], points))
        return out
