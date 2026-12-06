"""SLO-based verification: is the system giving users good-enough service after a recovery, and does it stay that way?

Not "does /health answer", but: real transactions through the entry point for a stabilization window, their error rate and latency
percentiles against the system's own SLO targets, and a look at every other service's metrics for NEW problems.

Result states (never optimistic):
  FULLY_RECOVERED      enough requests, targets met for the whole stabilization window, no other service in breach
  PARTIALLY_RECOVERED  the entry works within targets, but the window is not complete yet or another service is unhealthy / in breach
  SLO_DEGRADED         it answers, but too many requests fail or it is too slow (the classic "HTTP 200 and still broken")
  FAILED               the entry point mostly fails
  INCONCLUSIVE         too few measurements to say anything (this is never reported as success)
"""

from __future__ import annotations

import asyncio
import math
import time
from typing import Any

import httpx
from pydantic import BaseModel, Field

from app.schemas.system import SystemConfig
from app.slo.evaluator import collect_window, evaluate_slo
from app.tools.health import probe_system
from app.tools.prometheus import PrometheusClient, PrometheusError

STATES = ("FULLY_RECOVERED", "PARTIALLY_RECOVERED", "SLO_DEGRADED", "FAILED", "INCONCLUSIVE")


class SloVerification(BaseModel):
    state: str
    summary: str
    requests: int = 0
    failures: int = 0
    error_rate: float | None = None
    availability: float | None = None
    p50_s: float | None = None
    p95_s: float | None = None
    p99_s: float | None = None
    targets: dict[str, Any] = Field(default_factory=dict)
    window_s: float = 0.0
    stabilization_s: float = 0.0
    stabilization: str = "incomplete"  # complete | incomplete
    problems: list[str] = Field(default_factory=list)
    other_services: list[dict[str, Any]] = Field(default_factory=list)
    metrics_checked: bool = False


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, math.ceil(q * len(ordered)) - 1))]


async def _probe(http: httpx.AsyncClient, url: str, expected: int) -> tuple[bool, float | None]:
    started = time.perf_counter()
    try:
        resp = await http.get(url)
    except httpx.HTTPError:
        return False, None
    return resp.status_code == expected, time.perf_counter() - started


async def verify_slo(system: SystemConfig, http: httpx.AsyncClient) -> SloVerification:
    cfg, v = system.slo, system.verification
    assert cfg is not None
    targets = cfg.targets  # the transaction is judged against the system's own targets
    max_err = targets.max_error_rate if targets.max_error_rate is not None else 1.0 - targets.availability
    tdict = {"availability": targets.availability, "max_error_rate": max_err, "p95_latency_s": targets.p95_latency_s, "p99_latency_s": targets.p99_latency_s, "min_requests": cfg.verify_min_requests}
    await asyncio.sleep(v.settle_s)
    samples: list[tuple[float, bool, float | None]] = []
    started = time.monotonic()
    deadline = started + max(v.timeout_s, cfg.stabilization_s * 2)

    def window_stats() -> tuple[list[tuple[float, bool, float | None]], float]:
        now = time.monotonic()
        win = [s for s in samples if s[0] >= now - max(cfg.stabilization_s, 1e-9)]
        if len(win) < cfg.verify_min_requests:  # a slow system produces few requests per second: judge at least the last N, however long they took
            win = samples[-cfg.verify_min_requests:]
        span = (win[-1][0] - win[0][0]) if len(win) > 1 else 0.0
        return win, span

    def meets(win: list[tuple[float, bool, float | None]]) -> bool:
        fails = sum(1 for s in win if not s[1])
        lat = [s[2] for s in win if s[2] is not None]
        if len(win) < cfg.verify_min_requests or fails / len(win) > max_err:
            return False
        p95, p99 = percentile(lat, 0.95), percentile(lat, 0.99)
        return not ((targets.p95_latency_s is not None and p95 is not None and p95 > targets.p95_latency_s) or (targets.p99_latency_s is not None and p99 is not None and p99 > targets.p99_latency_s))

    while True:
        ok, latency = await _probe(http, str(v.endpoint), v.expected_status)
        samples.append((time.monotonic(), ok, latency))
        win, span = window_stats()
        complete = span >= cfg.stabilization_s * 0.9
        if complete and meets(win):
            break
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(cfg.verify_interval_s)

    win, span = window_stats()
    complete = span >= cfg.stabilization_s * 0.9
    n = len(win)
    fails = sum(1 for s in win if not s[1])
    lat = [s[2] for s in win if s[2] is not None]
    out = SloVerification(
        state="INCONCLUSIVE", summary="", requests=n, failures=fails, targets=tdict, window_s=round(span, 2), stabilization_s=cfg.stabilization_s,
        stabilization="complete" if complete else "incomplete", p50_s=percentile(lat, 0.5), p95_s=percentile(lat, 0.95), p99_s=percentile(lat, 0.99),
    )
    if n:
        out.error_rate, out.availability = fails / n, 1 - fails / n
    if n < cfg.verify_min_requests:
        out.summary = f"only {n} verification request(s) in the window, {cfg.verify_min_requests} needed: no verdict"
        return out
    probe_ok = True
    if out.error_rate is not None and out.error_rate >= 0.5:
        out.state = "FAILED"
        out.summary = f"{fails}/{n} verification requests failed ({out.error_rate:.0%})"
        return out
    if out.error_rate is not None and out.error_rate > max_err:
        out.problems.append(f"error rate {out.error_rate:.1%} > {max_err:.1%}")
        probe_ok = False
    if targets.p95_latency_s is not None and out.p95_s is not None and out.p95_s > targets.p95_latency_s:
        out.problems.append(f"p95 {out.p95_s:.2f}s > {targets.p95_latency_s:.2f}s")
        probe_ok = False
    if targets.p99_latency_s is not None and out.p99_s is not None and out.p99_s > targets.p99_latency_s:
        out.problems.append(f"p99 {out.p99_s:.2f}s > {targets.p99_latency_s:.2f}s")
        probe_ok = False
    if not probe_ok:
        out.state = "SLO_DEGRADED"
        out.summary = "the system answers but misses its objectives: " + "; ".join(out.problems)
        return out

    # the entry point is fine: has anything ELSE gone wrong (health of every service, metrics of every service, new breaches)?
    others: list[str] = []
    health = await probe_system(http, system)
    others += [f"{s.service_id}: health {s.state}" for s in health.services if s.state in ("unhealthy", "unreachable")]
    if system.prometheus_url is not None:
        window = f"{max(15, int(math.ceil(cfg.stabilization_s)))}s"  # short: errors from before the repair must have left it
        try:
            report = evaluate_slo(system, await collect_window(PrometheusClient.for_system(http, system), window), window_name=window)
            out.metrics_checked = True
            out.other_services = [{"service": s.service, "state": s.state, "error_rate": s.error_rate, "p95_s": s.p95_s} for s in report.services]
            others += [s.summary() for s in report.services if s.state == "breach"]
        except PrometheusError as exc:
            out.problems.append(f"metrics of the other services could not be read ({exc}); judged on the real transactions only")
    if others:
        out.problems += others
        out.state = "PARTIALLY_RECOVERED"
        out.summary = "the entry point meets its objectives, but: " + "; ".join(others)
    elif not complete:
        out.state = "PARTIALLY_RECOVERED"
        out.summary = f"objectives met, but only for {span:.1f}s of the {cfg.stabilization_s:g}s stabilization window"
    else:
        out.state = "FULLY_RECOVERED"
        out.summary = (f"{n} requests over {span:.1f}s: error rate {out.error_rate:.1%}, p95 {out.p95_s * 1000:.0f} ms" if out.p95_s is not None else f"{n} requests over {span:.1f}s: error rate {out.error_rate:.1%}") + "; no other service in breach"
    return out
