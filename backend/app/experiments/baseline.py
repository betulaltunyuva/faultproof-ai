"""Baseline: a simple threshold-only system, for comparison with the Multi-Agent version.

No LLM, no dependency graph, no Safety / Verification agents. It uses the same threshold detection
as the Monitoring Agent (same YAML thresholds), so detection is directly comparable. When an
incident opens it:

  1. takes the *worst* affected service as the root cause: highest 5xx rate, then highest p95
     latency, ties broken by the order of the system definition;
  2. restarts that service's container (through the recovery executor, which still enforces its
     own allow-list);
  3. declares success as soon as the restart was executed: there is no verification step.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

import httpx
from fastapi import FastAPI

from app.adapters.system_registry import SystemRegistry
from app.agents.monitoring_agent import MonitoringAgent
from app.api.routes import router
from app.config.settings import REPO_ROOT
from app.database.incidents import IncidentRepository
from app.schemas.incident import ProposedAction, RootCauseCandidate
from app.schemas.system import SystemConfig
from app.security.grant import GrantSigner, new_action_id
from app.tools.executor_client import ExecutorClient, ExecutorUnavailable
from app.tools.metrics import MetricsSnapshot, collect_metrics
from app.tools.prometheus import PrometheusClient, PrometheusError

log = logging.getLogger("faultproof.baseline")


def pick_worst(
    affected: list[str], metrics: MetricsSnapshot | None, order: list[str]
) -> tuple[str, str]:
    """The affected service in the worst shape, with the reason. Pure function."""
    if not affected:
        raise ValueError("no affected services")

    def score(service: str) -> tuple[float, float]:
        total = metrics.requests.get(service, 0.0) if metrics else 0.0
        error_rate = metrics.errors_5xx.get(service, 0.0) / total if total > 0 else 0.0
        return error_rate, (metrics.p95_latency_s.get(service, 0.0) if metrics else 0.0)

    ranked = sorted(affected, key=lambda s: (-score(s)[0], -score(s)[1], order.index(s) if s in order else len(order)))
    worst = ranked[0]
    error_rate, p95 = score(worst)
    if metrics is None:
        return worst, "no metrics available: first affected service in the system definition"
    return worst, f"worst of {len(affected)} affected services: 5xx rate {error_rate:.0%}, p95 {p95:.2f}s"


class ThresholdBaseline:
    def __init__(
        self,
        system: SystemConfig,
        http: httpx.AsyncClient,
        repo: IncidentRepository,
        executor: ExecutorClient,
        grants: GrantSigner | None = None,
    ) -> None:
        self.system = system
        self._http = http
        self._repo = repo
        self._executor = executor
        # The baseline has no Safety step by design (it is what the agents are compared against), so it signs its own grant:
        # experiments only, never part of the running platform.
        self._grants = grants
        self._tasks: set[asyncio.Task[Any]] = set()

    def choose(self, affected: list[str], metrics: MetricsSnapshot | None) -> tuple[str, str]:
        """Which service to treat as the root cause. The default is the threshold baseline's 'worst service'."""
        return pick_worst(affected, metrics, [s.id for s in self.system.services])

    def schedule(self, incident_id: str) -> None:
        task = asyncio.create_task(self._handle(incident_id), name=f"baseline-{incident_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def shutdown(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def _handle(self, incident_id: str) -> None:
        try:
            await self.handle(incident_id)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            log.exception("%s: baseline crashed", incident_id)

    async def handle(self, incident_id: str) -> dict[str, Any]:
        incident = self._repo.get(incident_id)
        assert incident is not None
        metrics: MetricsSnapshot | None = None
        if self.system.prometheus_url is not None:
            window = self.system.monitoring.window if self.system.monitoring else "30s"
            try:
                metrics = await collect_metrics(PrometheusClient.for_system(self._http, self.system), window)
            except PrometheusError:
                metrics = None

        worst, reason = self.choose(incident.affected_services, metrics)
        container = self.system.service(worst).container  # type: ignore[union-attr]
        now = lambda: datetime.now(timezone.utc).isoformat(timespec="milliseconds")  # noqa: E731

        self._repo.set_root_causes(incident_id, [RootCauseCandidate(service=worst, reason=reason)], now())
        output: dict[str, Any] = {"worst_service": worst, "reason": reason, "container": container}
        if container is None:
            output.update(outcome="no_action", claimed_recovered=False)
        else:
            self._repo.set_proposed_action(incident_id, ProposedAction(type="restart", target=container), now())
            try:
                if self._grants is None:
                    result = await self._executor.execute("restart", container, incident_id)
                else:
                    action_id = new_action_id()
                    grant = self._grants.sign(action="restart", target=container, incident_id=incident_id, action_id=action_id)
                    result = await self._executor.execute("restart", container, incident_id, action_id, grant=grant)
                executed = result.status == "executed"
                output.update(executor_status=result.status, detail=result.detail)
            except ExecutorUnavailable as exc:
                executed = False
                output.update(executor_status="unavailable", detail=str(exc))
            # No verification: "the restart worked" is taken as "the incident is fixed".
            output.update(outcome="action_executed" if executed else "action_failed", claimed_recovered=executed)
            self._repo.set_stage_status(incident_id, now(), recovery_status="executed" if executed else "failed")
        self._repo.add_decision(
            incident_id, "baseline", 1, "ok", {"affected_services": incident.affected_services}, output, now()
        )
        log.info("%s: baseline %s", incident_id, output)
        return output


def create_baseline_app(
    registry: SystemRegistry,
    db_path: str,
    executor_url: str,
    http_timeout_s: float = 2.0,
    baseline_cls: type[ThresholdBaseline] = ThresholdBaseline,
) -> FastAPI:
    """The same API as the real backend, but incidents are handled by the threshold baseline."""

    @asynccontextmanager
    async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
        http = httpx.AsyncClient(timeout=http_timeout_s)
        repo = IncidentRepository(db_path)
        app.state.registry, app.state.http, app.state.incidents = registry, http, repo
        executor = ExecutorClient(http, executor_url)
        grants = GrantSigner.from_environment(REPO_ROOT)
        baselines: list[ThresholdBaseline] = []
        tasks: list[asyncio.Task[None]] = []
        for system in registry.all():
            if system.monitoring is None:
                continue
            baseline = baseline_cls(system, http, repo, executor, grants)
            baselines.append(baseline)
            monitor = MonitoringAgent(system, http, repo, on_incident_opened=baseline.schedule)
            tasks.append(asyncio.create_task(monitor.run_forever(), name=f"monitoring-{system.system_id}"))
        yield
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for baseline in baselines:
            await baseline.shutdown()
        await http.aclose()

    app = FastAPI(title="FaultProof AI (threshold baseline)", lifespan=lifespan)
    app.include_router(router)
    return app
