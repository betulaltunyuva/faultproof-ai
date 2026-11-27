"""Monitoring Agent: threshold-based detection of failures; opens and updates incidents.

It only observes. It does not look for root causes (that is the Diagnosis Agent's job):
symptoms are plain observations such as "5xx rate 100%" or "dependency redis unreachable".
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone

import httpx

from app.database.incidents import IncidentRepository
from app.schemas.system import MonitoringConfig, SystemConfig, SystemStatus
from app.tools.health import probe_system
from app.tools.metrics import MetricsSnapshot, collect_metrics
from app.tools.prometheus import PrometheusClient, PrometheusError

log = logging.getLogger("faultproof.monitoring")


@dataclass
class CheckResult:
    action: str  # none | pending | opened | updated | resolved | skipped
    incident_id: str | None = None
    affected_services: list[str] = field(default_factory=list)
    symptoms: list[str] = field(default_factory=list)


def evaluate(
    system: SystemConfig,
    config: MonitoringConfig,
    health: SystemStatus,
    metrics: MetricsSnapshot | None,
) -> dict[str, list[str]]:
    """Pure detection logic. Returns ``{service_id: [symptoms]}`` for services over a threshold."""
    findings: dict[str, list[str]] = {}

    def add(service_id: str, symptom: str) -> None:
        findings.setdefault(service_id, []).append(f"{service_id}: {symptom}")

    known = {s.id for s in system.services}

    for svc in health.services:
        if svc.state == "unreachable":
            add(svc.service_id, "health check failed (unreachable)")
        elif svc.state == "unhealthy":
            add(svc.service_id, f"health check failed (HTTP {svc.http_status})")

    if metrics is not None:
        for service_id, total in metrics.requests.items():
            if service_id not in known or total < config.min_requests:
                continue
            rate = metrics.errors_5xx.get(service_id, 0.0) / total
            if rate > config.error_rate_threshold:
                add(service_id, f"5xx error rate {rate:.0%} (threshold {config.error_rate_threshold:.0%})")
            p95 = metrics.p95_latency_s.get(service_id)
            if config.p95_latency_s is not None and p95 is not None and p95 > config.p95_latency_s:
                add(service_id, f"p95 latency {p95:.2f}s (threshold {config.p95_latency_s:.2f}s)")
        for service_id, dependency in metrics.dependencies_down:
            if service_id in known:
                add(service_id, f"dependency '{dependency}' unreachable (dependency_up=0)")

    # Keep the order of the system definition so output is stable.
    return {s.id: findings[s.id] for s in system.services if s.id in findings}


class MonitoringAgent:
    def __init__(
        self,
        system: SystemConfig,
        http: httpx.AsyncClient,
        repo: IncidentRepository,
        on_incident_opened: Callable[[str], None] | None = None,
    ) -> None:
        if system.monitoring is None:
            raise ValueError(f"system '{system.system_id}' has no 'monitoring' section")
        self.system = system
        self.config: MonitoringConfig = system.monitoring
        self._http = http
        self._repo = repo
        self._on_incident_opened = on_incident_opened
        self._prometheus = (
            PrometheusClient(http, str(system.prometheus_url)) if system.prometheus_url else None
        )
        self._bad_streak = 0
        self._good_streak = 0

    async def _collect_metrics(self) -> MetricsSnapshot | None:
        """Returns None when Prometheus is not configured or not reachable."""
        if self._prometheus is None:
            return None
        try:
            return await collect_metrics(self._prometheus, self.config.window)
        except PrometheusError as exc:
            log.warning("%s: %s", self.system.system_id, exc)
            return None

    async def check_once(self) -> CheckResult:
        health = await probe_system(self._http, self.system)
        metrics = await self._collect_metrics()
        findings = evaluate(self.system, self.config, health, metrics)
        now = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
        open_incident = self._repo.get_open(self.system.system_id)

        if not findings:
            if metrics is None:
                # Without metrics a clean health check is not enough to call the system recovered.
                return CheckResult(action="skipped")
            self._bad_streak = 0
            self._good_streak += 1
            if open_incident and self._good_streak >= self.config.resolve_checks:
                self._repo.resolve(open_incident.incident_id, now)
                self._good_streak = 0
                return CheckResult(action="resolved", incident_id=open_incident.incident_id)
            return CheckResult(action="none", incident_id=open_incident.incident_id if open_incident else None)

        self._good_streak = 0
        self._bad_streak += 1
        symptoms = [s for items in findings.values() for s in items]
        if not health.verification_ok and health.verification_status is not None:
            symptoms.append(f"end-to-end verification failed (HTTP {health.verification_status})")
        elif not health.verification_ok:
            symptoms.append("end-to-end verification failed (unreachable)")
        affected = list(findings)

        if open_incident:
            # Ongoing failure: update the existing incident instead of opening another one.
            seen = {*open_incident.affected_services, *affected}
            merged = [svc.id for svc in self.system.services if svc.id in seen]
            self._repo.update_findings(open_incident.incident_id, merged, symptoms, now)
            return CheckResult("updated", open_incident.incident_id, merged, symptoms)

        if self._bad_streak < self.config.confirm_checks:
            return CheckResult("pending", None, affected, symptoms)

        created = self._repo.create(self.system.system_id, affected, symptoms, now)
        return CheckResult("opened", created.incident_id, affected, symptoms)

    async def run_forever(self) -> None:
        log.info("monitoring started for %s (every %ss)", self.system.system_id, self.config.interval_s)
        while True:
            try:
                result = await self.check_once()
                if result.action in {"opened", "resolved"}:
                    log.info("%s: incident %s %s", self.system.system_id, result.incident_id, result.action)
                if result.action == "opened" and self._on_incident_opened and result.incident_id:
                    self._on_incident_opened(result.incident_id)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a failed cycle must never kill the loop
                log.exception("%s: monitoring cycle failed", self.system.system_id)
            await asyncio.sleep(self.config.interval_s)
