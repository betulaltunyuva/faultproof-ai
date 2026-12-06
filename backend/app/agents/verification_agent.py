"""Verification Agent: after a recovery, checks that the system really works again.

It re-runs the health checks and the real transaction (the system's verification endpoint) until
``required_passes`` consecutive checks are fully healthy, or ``timeout_s`` is over. A recovery that
does not make the failure go away is never reported as a success.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any

import httpx

from app.schemas.system import SystemConfig, SystemStatus
from app.reliability.runtime import beat
from app.tools.health import probe_system


@dataclass
class VerificationRun:
    verified: bool
    checks: list[dict[str, Any]]
    summary: str
    state: str | None = None  # FULLY_RECOVERED | PARTIALLY_RECOVERED | SLO_DEGRADED | FAILED | INCONCLUSIVE (None only for objects built by older code)
    slo: dict[str, Any] | None = None  # the measurement behind the state, when the system defines SLOs
    async_check: dict[str, Any] | None = None  # the synthetic-job check of a queue + worker system (submitted, queued, processed, backlog trend)

    def __post_init__(self) -> None:
        if self.state is None:
            self.state = "FULLY_RECOVERED" if self.verified else "FAILED"


def _is_healthy(status: SystemStatus) -> tuple[bool, list[str]]:
    problems = [f"{s.service_id}: {s.state}" for s in status.services if s.state in ("unhealthy", "unreachable")]
    if not status.verification_ok:
        latency = f" in {status.verification_latency_ms:.0f} ms" if status.verification_latency_ms is not None else ""
        problems.append(f"verification endpoint returned {status.verification_status}{latency}")
    return not problems, problems


class VerificationAgent:
    name = "verification"

    def __init__(self, system: SystemConfig, http: httpx.AsyncClient, check_slo: bool = True, check_async: bool = True) -> None:
        self.system = system
        self._http = http
        self._check_slo = check_slo
        self._check_async = check_async  # a throw-away sandbox copy has no traffic history and no stabilization window to wait for

    async def run(self) -> VerificationRun:
        cfg = self.system.verification
        await asyncio.sleep(cfg.settle_s)
        started = time.monotonic()
        checks: list[dict[str, Any]] = []
        consecutive = 0
        while True:
            status = await probe_system(self._http, self.system)
            beat()  # a verification that keeps probing is alive, however long it takes
            healthy, problems = _is_healthy(status)
            consecutive = consecutive + 1 if healthy else 0
            checks.append(
                {
                    "checked_at": status.checked_at,
                    "healthy": healthy,
                    "problems": problems,
                    "services": {s.service_id: s.state for s in status.services},
                    "transaction": {
                        "endpoint": str(cfg.endpoint),
                        "status": status.verification_status,
                        "expected": cfg.expected_status,
                        "ok": status.verification_ok,
                    },
                }
            )
            if consecutive >= cfg.required_passes:
                base = f"{consecutive} consecutive healthy checks; the real transaction succeeds"
                slo_cfg = self.system.slo
                run = VerificationRun(True, checks, base)
                if self._check_slo and slo_cfg is not None and slo_cfg.enabled and slo_cfg.verify:
                    # "healthy" is not enough: measure the objectives for a stabilization window (a service can answer 200 and still be unusable)
                    from app.slo.verify import verify_slo

                    result = await verify_slo(self.system, self._http)
                    run = VerificationRun(result.state == "FULLY_RECOVERED", checks, f"{base}; SLO check: {result.state.replace('_', ' ').lower()}: {result.summary}", result.state, result.model_dump(mode="json"))
                acfg = self.system.async_work
                if self._check_async and run.verified and acfg is not None and acfg.enabled and acfg.verify is not None and acfg.verify.enabled:
                    # queue and worker: a job must really go through (submitted, queued, processed, done) and the backlog must not be growing
                    from app.asyncwork.verify import verify_async

                    a = await verify_async(self._http, self.system)
                    run = VerificationRun(a.ok, checks, f"{run.summary}; async check: {a.state.replace('_', ' ').lower()}: {a.summary}", a.state, run.slo, a.model_dump(mode="json"))
                return run
            if time.monotonic() - started >= cfg.timeout_s:
                last = checks[-1]["problems"]
                return VerificationRun(False, checks, f"still failing after {cfg.timeout_s:g}s: {', '.join(last) or 'not stable'}", "FAILED")
            await asyncio.sleep(cfg.interval_s)


FAULT_WINDOW = "15s"  # short on purpose: errors from before the repair must leave the window quickly (Prometheus scrapes every 5 s)


@dataclass
class FaultVerification:
    state: str  # "passed" | "failed" | "inconclusive"
    checks: list[dict[str, Any]]
    summary: str


async def verify_fault(system: SystemConfig, http: httpx.AsyncClient, services: list[str]) -> FaultVerification:
    """Is THIS fault's part of the system healthy again? (Its services only; the end-to-end transaction is checked separately.)

    A service counts as healthy when its health endpoint answers (if it has one), its 5xx rate and p95 latency are under the
    Monitoring thresholds and no caller reports it down. If neither health endpoints nor metrics exist for these services there is
    nothing to base a verdict on: the result is "inconclusive", never "passed".
    """
    from app.tools.metrics import collect_metrics
    from app.tools.prometheus import PrometheusClient, PrometheusError

    cfg = system.verification
    monitoring = system.monitoring
    prometheus = PrometheusClient.for_system(http, system) if system.prometheus_url else None
    await asyncio.sleep(cfg.settle_s)
    started = time.monotonic()
    checks: list[dict[str, Any]] = []
    consecutive = 0
    while True:
        problems: list[str] = []
        sources = 0
        status = await probe_system(http, system)
        for s in status.services:
            if s.service_id in services and s.state != "unknown":
                sources += 1
                if s.state in ("unhealthy", "unreachable"):
                    problems.append(f"{s.service_id}: health {s.state}")
        if prometheus is not None:
            try:
                metrics = await collect_metrics(prometheus, FAULT_WINDOW)
                sources += 1
                for service in services:
                    total = metrics.requests.get(service, 0.0)
                    min_requests = monitoring.min_requests if monitoring else 1
                    if monitoring and total >= min_requests:
                        rate = metrics.errors_5xx.get(service, 0.0) / total
                        if rate > monitoring.error_rate_threshold:
                            problems.append(f"{service}: 5xx rate {rate:.0%}")
                        p95 = metrics.p95_latency_s.get(service)
                        if monitoring.p95_latency_s is not None and p95 is not None and p95 > monitoring.p95_latency_s:
                            problems.append(f"{service}: p95 {p95:.2f}s")
                    if any(svc == service for svc, _ in metrics.dependencies_down):
                        problems.append(f"{service}: a dependency is reported down")
                    if any(dep == service for _, dep in metrics.dependencies_down):
                        problems.append(f"{service}: reported down by a caller")
            except PrometheusError as exc:
                problems.append(f"metrics unreadable ({exc})")
        acfg = system.async_work
        if acfg is not None and acfg.enabled and prometheus is not None and ({acfg.worker, acfg.queue} & set(services)):
            from app.asyncwork import assess_async, collect_async
            from app.asyncwork.verify import CURRENT_KINDS

            try:
                report = assess_async(system, await collect_async(http, system, prometheus))
                sources += 1
                problems += [c.summary for c in report.conditions if c.kind in CURRENT_KINDS and c.service in services]
            except Exception as exc:  # noqa: BLE001
                problems.append(f"async state unreadable ({type(exc).__name__})")
        if sources == 0:
            return FaultVerification("inconclusive", checks, "no health endpoint or metric exists for these services: nothing to verify against")
        healthy = not problems
        consecutive = consecutive + 1 if healthy else 0
        checks.append({"checked_at": status.checked_at, "healthy": healthy, "problems": problems})
        if consecutive >= cfg.required_passes:
            return FaultVerification("passed", checks, f"{consecutive} consecutive healthy checks of {services}")
        if time.monotonic() - started >= cfg.timeout_s:
            return FaultVerification("failed", checks, f"still failing after {cfg.timeout_s:g}s: {', '.join(checks[-1]['problems']) or 'not stable'}")
        await asyncio.sleep(cfg.interval_s)
