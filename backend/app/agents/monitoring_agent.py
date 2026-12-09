"""Monitoring Agent: threshold-based detection of failures (plus an optional learned anomaly detector); opens and updates incidents.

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

from app.anomaly import AnomalyMonitor, incident_periods
from app.database.incidents import IncidentRepository
from app.schemas.system import MonitoringConfig, SystemConfig, SystemStatus
from app.tools.health import probe_system
from app.asyncwork import assess_async, collect_async
from app.asyncwork.evidence import async_findings as confirmed_async_findings
from app.predictive import PredictiveMonitor, PredictiveStore
from app.slo import SloStore, collect_window, evaluate_slo
from app.slo.evaluator import slo_findings as confirmed_slo_findings
from app.tools.metrics import MetricsSnapshot, collect_metrics
from app.tools.prometheus import PrometheusClient, PrometheusError

log = logging.getLogger("faultproof.monitoring")


@dataclass
class CheckResult:
    action: str  # none | pending | opened | updated | resolved | skipped
    incident_id: str | None = None
    affected_services: list[str] = field(default_factory=list)
    symptoms: list[str] = field(default_factory=list)
    new_services: list[str] = field(default_factory=list)  # services that started failing while the incident was already open


def evaluate(
    system: SystemConfig,
    config: MonitoringConfig,
    health: SystemStatus,
    metrics: MetricsSnapshot | None,
    slo_findings: dict[str, list[str]] | None = None,
    async_findings: dict[str, list[str]] | None = None,
    anomaly_findings: dict[str, list[str]] | None = None,
) -> dict[str, list[str]]:
    """Pure detection logic. Returns ``{service_id: [symptoms]}`` for services over a threshold (or in a confirmed SLO breach, or anomalous to a learned model)."""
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

    for extra in (slo_findings, async_findings, anomaly_findings):
        for service_id, symptoms in (extra or {}).items():
            if service_id in known:
                for symptom in symptoms:
                    add(service_id, symptom)

    # Keep the order of the system definition so output is stable.
    return {s.id: findings[s.id] for s in system.services if s.id in findings}


class MonitoringAgent:
    def __init__(
        self,
        system: SystemConfig,
        http: httpx.AsyncClient,
        repo: IncidentRepository,
        on_incident_opened: Callable[[str], None] | None = None,
        on_incident_updated: Callable[[str], None] | None = None,
        slo_store: SloStore | None = None,
        predictive_store: PredictiveStore | None = None,
    ) -> None:
        if system.monitoring is None:
            raise ValueError(f"system '{system.system_id}' has no 'monitoring' section")
        self.system = system
        self.config: MonitoringConfig = system.monitoring
        self._http = http
        self._repo = repo
        self._on_incident_opened = on_incident_opened
        self._on_incident_updated = on_incident_updated
        self._prometheus = (
            PrometheusClient.for_system(http, system) if system.prometheus_url else None
        )
        self._bad_streak = 0
        self._good_streak = 0
        self._first_bad_at: str | None = None  # first failing check of the current bad streak (the incident keeps it: confirmation time)
        slo = system.slo
        self._slo_store = (slo_store or SloStore(repo.db_path)) if slo is not None and slo.enabled and system.prometheus_url else None
        self.last_slo = None  # the latest SloReport (also stored: dashboard timeline, breach durations)
        self._async_streak: dict[str, int] = {}  # condition kind -> consecutive evaluations that showed it
        self.last_async = None  # the latest AsyncAssessment
        # Feature 13: early warnings from the metric history. Read-only; a warning is not an incident and never starts a recovery.
        pred = system.predictive
        self.predictive: PredictiveMonitor | None = (
            PredictiveMonitor(system, predictive_store or PredictiveStore(repo.db_path), prom=self._prometheus, recheck=self._health_states)
            if pred is not None and pred.enabled and self._prometheus is not None else None
        )
        # Learned anomaly detection next to the thresholds (off unless the system turns it on).
        self.anomaly: AnomalyMonitor | None = (
            AnomalyMonitor(system, self._prometheus, lambda now: incident_periods(repo, system.system_id, now))
            if self.config.anomaly.enabled and self._prometheus is not None else None
        )

    async def _collect_metrics(self) -> MetricsSnapshot | None:
        """Returns None when Prometheus is not configured or not reachable."""
        if self._prometheus is None:
            return None
        try:
            return await collect_metrics(self._prometheus, self.config.window)
        except PrometheusError as exc:
            log.warning("%s: %s", self.system.system_id, exc)
            return None

    async def _slo_findings(self) -> dict[str, list[str]]:
        """Evaluate the objectives over the evaluation window. Only CONFIRMED breaches (and only with enough traffic) become findings."""
        slo = self.system.slo
        if self._slo_store is None or slo is None:
            return {}
        try:
            prom = self._prometheus
            window = await collect_window(prom, slo.evaluation_window)  # type: ignore[arg-type]
            budget = await collect_window(prom, slo.budget_window) if slo.budget_window != slo.evaluation_window else window  # type: ignore[arg-type]
            report = evaluate_slo(self.system, window, budget, slo.evaluation_window)
        except PrometheusError as exc:
            log.warning("%s: SLO evaluation skipped: %s", self.system.system_id, exc)
            return {}
        self.last_slo = report
        confirmed = self._slo_store.observe(report, slo.breach_confirm)
        return confirmed_slo_findings(report, confirmed) if slo.detect else {}

    async def _async_findings(self) -> dict[str, list[str]]:
        """Queue/worker trouble that /health does not show. A condition counts only after ``confirm`` evaluations in a row; an idle or briefly busy system never does."""
        cfg = self.system.async_work
        if cfg is None or not cfg.enabled or self._prometheus is None:
            return {}
        try:
            report = assess_async(self.system, await collect_async(self._http, self.system, self._prometheus))
        except Exception as exc:  # noqa: BLE001 - a broken observer must not stop monitoring
            log.warning("%s: async evaluation skipped: %s", self.system.system_id, exc)
            return {}
        self.last_async = report
        now_kinds = {c.kind for c in report.conditions}
        self._async_streak = {k: self._async_streak.get(k, 0) + 1 for k in now_kinds}
        confirmed = {k for k, n in self._async_streak.items() if n >= cfg.confirm}
        return confirmed_async_findings(report, confirmed) if cfg.detect else {}

    async def _anomaly_findings(self, metrics: MetricsSnapshot | None) -> dict[str, list[str]]:
        if self.anomaly is None:
            return {}
        try:
            return await self.anomaly.findings(metrics)
        except Exception as exc:  # noqa: BLE001 - a broken model must not stop threshold detection
            log.warning("%s: anomaly detection skipped: %s", self.system.system_id, exc)
            return {}

    async def _health_states(self) -> dict[str, str]:
        """Read-only re-check used when a warning appears."""
        status = await probe_system(self._http, self.system)
        return {svc.service_id: svc.state for svc in status.services}

    def _open_incident_map(self) -> dict[str, str]:
        open_incident = self._repo.get_open(self.system.system_id)
        return {svc: open_incident.incident_id for svc in open_incident.affected_services} if open_incident else {}

    async def predictive_cycle(self) -> None:
        """One evaluation of the metric history. Failures here never affect the detection of real incidents."""
        if self.predictive is None:
            return
        try:
            await self.predictive.cycle(open_incidents=self._open_incident_map())
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("%s: predictive cycle failed", self.system.system_id)

    async def _predictive_loop(self) -> None:
        assert self.predictive is not None
        while True:
            await self.predictive_cycle()
            await asyncio.sleep(self.predictive.next_interval_s())

    def _link_predictive(self, result: CheckResult) -> None:
        """A real incident opened or grew: warnings of this system that predicted it keep their history and point at it (status ACTUAL_INCIDENT)."""
        if self.predictive is None or result.incident_id is None or result.action not in ("opened", "updated"):
            return
        try:
            self.predictive.link_incident(result.incident_id, result.affected_services)
        except Exception:  # noqa: BLE001
            log.exception("%s: linking early warnings to %s failed", self.system.system_id, result.incident_id)

    async def check_once(self) -> CheckResult:
        result = await self._check_once()
        self._link_predictive(result)
        return result

    async def _check_once(self) -> CheckResult:
        health = await probe_system(self._http, self.system)
        metrics = await self._collect_metrics()
        findings = evaluate(self.system, self.config, health, metrics, await self._slo_findings(), await self._async_findings(), await self._anomaly_findings(metrics))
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
        if self._bad_streak == 1:
            self._first_bad_at = now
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
            grown = [s for s in merged if s not in open_incident.affected_services]
            return CheckResult("updated", open_incident.incident_id, merged, symptoms, grown)

        if self._bad_streak < self.config.confirm_checks:
            return CheckResult("pending", None, affected, symptoms)

        created = self._repo.create(self.system.system_id, affected, symptoms, now, first_bad_at=self._first_bad_at)
        return CheckResult("opened", created.incident_id, affected, symptoms)

    async def run_forever(self) -> None:
        log.info("monitoring started for %s (every %ss)", self.system.system_id, self.config.interval_s)
        ptask = asyncio.create_task(self._predictive_loop(), name=f"predictive-{self.system.system_id}") if self.predictive is not None else None
        try:
            await self._run_loop()
        finally:
            if ptask is not None:
                ptask.cancel()
                await asyncio.gather(ptask, return_exceptions=True)

    async def _run_loop(self) -> None:
        while True:
            try:
                result = await self.check_once()
                if result.action in {"opened", "resolved"}:
                    log.info("%s: incident %s %s", self.system.system_id, result.incident_id, result.action)
                if result.action == "opened" and self._on_incident_opened and result.incident_id:
                    self._on_incident_opened(result.incident_id)
                if result.action == "updated" and self._on_incident_updated and result.incident_id:  # the orchestrator decides whether this is news
                    self._on_incident_updated(result.incident_id)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - a failed cycle must never kill the loop
                log.exception("%s: monitoring cycle failed", self.system.system_id)
            await asyncio.sleep(self.config.interval_s)
