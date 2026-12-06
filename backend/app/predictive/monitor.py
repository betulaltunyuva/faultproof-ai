"""PredictiveMonitor: one evaluation = read history (Prometheus range queries, read-only) -> judge -> manage warnings. It never touches the recovery chain.

It is driven by the Monitoring Agent (``MonitoringAgent`` owns one per system that enables ``predictive:``).
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from app.predictive.assess import assess_system
from app.predictive.lifecycle import WarningManager
from app.predictive.metrics import build_catalog, collect_series
from app.predictive.model import ACTIVE_STATUSES, Assessment, Series
from app.predictive.store import PredictiveStore
from app.schemas.system import PredictiveConfig, SystemConfig
from app.tools.prometheus import PrometheusClient, PrometheusError

log = logging.getLogger("faultproof.predictive")

Collector = Callable[[float], Awaitable[tuple[list[Series], dict[str, str]]]]
Recheck = Callable[[], Awaitable[dict[str, str]]]


class PredictiveMonitor:
    def __init__(self, system: SystemConfig, store: PredictiveStore | Path | str, prom: PrometheusClient | None = None, collector: Collector | None = None,
                 recheck: Recheck | None = None) -> None:
        if system.predictive is None or not system.predictive.enabled:
            raise ValueError(f"system '{system.system_id}' has no enabled 'predictive' section")
        self.system = system
        self.cfg: PredictiveConfig = system.predictive
        self.store = store if isinstance(store, PredictiveStore) else PredictiveStore(store)
        self.manager = WarningManager(self.store, system, self.cfg)
        self._prom = prom
        self._collector = collector
        self._recheck = recheck
        self._catalog = build_catalog(system, self.cfg)
        self.last: Assessment | None = None
        self._fast = 0

    async def read(self, now: float) -> tuple[list[Series], dict[str, str], str | None]:
        """Collect the history up to ``now``. Returns (series, per-metric problems, unavailable reason)."""
        try:
            if self._collector is not None:
                series, problems = await self._collector(now)
            elif self._prom is not None:
                series, problems = await collect_series(self._prom, self.system, self.cfg, now, self._catalog)
            else:
                return [], {}, "no Prometheus configured for this system"
        except PrometheusError as exc:
            return [], {}, str(exc)
        if problems and not series:
            return [], problems, "; ".join(sorted(set(problems.values()))[:2])
        return series, problems, None

    async def assess(self, now: float | None = None, open_services: set[str] | None = None) -> Assessment:
        """Read-only judgement (nothing is stored): used by the API for the live picture."""
        now = time.time() if now is None else now
        series, _problems, unavailable = await self.read(now)
        return assess_system(self.system, series, self.cfg, now, open_services, unavailable, self._catalog)

    async def cycle(self, now: float | None = None, open_incidents: dict[str, str] | None = None) -> Assessment:
        """Judge and update the warnings. ``open_incidents``: services of the currently open incident -> its id."""
        now = time.time() if now is None else now
        a = await self.assess(now, set(open_incidents or {}))
        changes = self.manager.apply(a, now, open_incidents)
        self.last = a
        created = [c for c in changes if c["change"] == "created"]
        if created and self._recheck is not None:
            try:  # extra READ-ONLY measurement: the services' health endpoints
                health = await self._recheck()
                for c in created:
                    w = self.store.get(c["warning_id"])
                    if w:
                        ev = {**w["evidence"], "health_recheck": health}
                        self.store.update(c["warning_id"], now, evidence=ev)
                        self.store.event(c["warning_id"], "recheck", "read-only health re-check of the system's services", now, {"health": health})
            except Exception as exc:  # noqa: BLE001 - a failed extra check never stops the evaluation
                log.warning("%s: predictive health re-check failed: %s", self.system.system_id, exc)
        for c in changes:
            if c["change"] in ("created", "escalated", "linked_incident", "expired", "resolved_warning"):
                log.info("%s: early warning %s %s", self.system.system_id, c.get("warning_id"), c["change"])
        return a

    def link_incident(self, incident_id: str, affected: list[str], now: float | None = None) -> list[str]:
        return self.manager.link_incident(self.system.system_id, incident_id, affected, time.time() if now is None else now)

    def next_interval_s(self) -> float:
        """Faster, but bounded, while a warning is active (``max_fast_cycles`` in a row, then back to the normal pace)."""
        active = bool(self.store.active(self.system.system_id))
        if not active:
            self._fast = 0
            return self.cfg.interval_s
        if self._fast < self.cfg.max_fast_cycles:
            self._fast += 1
            return min(self.cfg.fast_interval_s, self.cfg.interval_s)
        return self.cfg.interval_s


def open_warnings(store: PredictiveStore, system_id: str) -> list[dict[str, Any]]:
    return [w for w in store.list(system_id, ACTIVE_STATUSES, limit=200)]
