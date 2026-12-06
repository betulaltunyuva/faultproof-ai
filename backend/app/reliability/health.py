"""The platform's own health: each component is HEALTHY, DEGRADED, UNAVAILABLE or UNKNOWN. Missing telemetry is UNKNOWN, never healthy.

Everything is measured when asked (a short probe with a timeout) or read from what really happened to recent calls; nothing is assumed. The language model is
never called by a health check (its state comes from its recent real calls), and no key or token is ever included.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any

import httpx

from app.reliability.runtime import DEPS, PROGRESS

HEALTHY, DEGRADED, UNAVAILABLE, UNKNOWN = "HEALTHY", "DEGRADED", "UNAVAILABLE", "UNKNOWN"
_ORDER = {HEALTHY: 0, UNKNOWN: 1, DEGRADED: 2, UNAVAILABLE: 3}


def _item(cid: str, label: str, state: str, detail: str, **extra: Any) -> dict[str, Any]:
    return {"id": cid, "label": label, "state": state, "detail": detail, "checked_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), **extra}


def _worst(states: list[str]) -> str:
    return max(states, key=lambda s: _ORDER[s]) if states else UNKNOWN


class HealthMonitor:
    def __init__(self, app_state: Any) -> None:
        self.s = app_state
        self._cache: tuple[float, dict[str, Any]] | None = None

    @property
    def rel(self) -> Any:
        return getattr(self.s, "reliability", None)

    async def snapshot(self, force: bool = False) -> dict[str, Any]:
        ttl = self.rel.config.health_cache_s if self.rel else 4.0
        if not force and self._cache and time.monotonic() - self._cache[0] < ttl:
            return self._cache[1]
        components = await asyncio.gather(self._backend(), self._database(), self._orchestrator(), self._agents(), self._llm(), self._prometheus(), self._executor())
        flat = [c for c in components if c]
        summary = self._summary(flat)
        data = {"generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "overall": _worst([c["state"] for c in flat if c["state"] != UNKNOWN] or [UNKNOWN]),
                "components": flat, "breakers": DEPS.snapshot(), **summary, "recent_events": self.rel.store.events(15) if self.rel else []}
        self._cache = (time.monotonic(), data)
        return data

    # --- components -------------------------------------------------------------------------------------------------------------------------------

    async def _backend(self) -> dict[str, Any]:
        up = time.time() - self.rel.started_at if self.rel else None
        return _item("backend", "Backend API", HEALTHY, "answering this request" + (f"; up {up / 60:.0f} min" if up is not None else ""), uptime_s=round(up) if up is not None else None)

    async def _database(self) -> dict[str, Any]:
        if self.rel is None:
            return _item("database", "Database (SQLite)", UNKNOWN, "no reliability store is attached to this backend")
        try:
            took = await asyncio.to_thread(self.rel.store.probe_write)
        except Exception as exc:  # noqa: BLE001
            return _item("database", "Database (SQLite)", UNAVAILABLE, f"write probe failed ({type(exc).__name__}): new recovery actions are refused until it works")
        slow = took > self.rel.config.slow_db_s
        return _item("database", "Database (SQLite)", DEGRADED if slow else HEALTHY, f"write + read back in {took * 1000:.0f} ms" + ("; slow" if slow else ""), latency_ms=round(took * 1000))

    async def _orchestrator(self) -> dict[str, Any]:
        orch = getattr(self.s, "orchestrator", None)
        if orch is None:
            return _item("orchestrator", "Orchestrator", UNKNOWN, "this backend does not run the agents (monitoring is off)")
        alive = PROGRESS.watcher_alive(3 * (self.rel.config.watch_interval_s if self.rel else 5.0) + 5.0)
        if alive is None:
            return _item("orchestrator", "Orchestrator", UNKNOWN, "the resume/watchdog loop has not reported yet")
        return _item("orchestrator", "Orchestrator", HEALTHY if alive else DEGRADED, "resume and watchdog loops are running" if alive else "the resume/watchdog loop has stopped reporting: interrupted runs may not be resumed")

    async def _agents(self) -> dict[str, Any]:
        dur = getattr(self.s, "durability", None)
        if dur is None or getattr(self.s, "orchestrator", None) is None:
            return _item("agents", "Agent runs", UNKNOWN, "no run information (agents are not running here)", running=None, stuck=None)
        active = [r for r in dur.list_runs(300) if r.finished_at is None]
        running = [r for r in active if r.status == "running"]
        stuck = self.rel.store.flags(open_only=True) if self.rel else []
        state = DEGRADED if stuck else HEALTHY
        detail = f"{len(running)} running, {len(stuck)} stuck" + (f" (longest idle {max(f['idle_s'] for f in stuck):.0f}s)" if stuck else "")
        return _item("agents", "Agent runs", state, detail, running=len(running), stuck=len(stuck), active=len(active))

    async def _llm(self) -> dict[str, Any]:
        llm = getattr(self.s, "llm", None)
        if llm is None:
            return _item("llm", "Gemini / language model", UNKNOWN, "no model is configured in this backend")
        st = llm.status()
        brk = DEPS.view("llm")
        mapping = {"available": HEALTHY, "degraded": DEGRADED, "unavailable": UNAVAILABLE, "quota_exhausted": UNAVAILABLE, "mock": UNKNOWN}
        state = mapping.get(st.get("state", ""), UNKNOWN)
        detail = st.get("message", "")
        if brk["state"] != "closed":
            state, detail = _worst([state, DEGRADED]) if state != UNAVAILABLE else state, f"circuit breaker {brk['state']}; " + detail
        if st.get("state") == "available" and not st.get("requests"):
            state, detail = UNKNOWN, "no request has been made yet: the model's availability has not been observed"
        return _item("llm", "Gemini / language model", state, detail, model_state=st.get("state"), breaker=brk["state"], last_error_kind=st.get("last_error_kind"), quota_resets_in_s=st.get("quota_resets_in_s"))

    async def _prometheus(self) -> dict[str, Any]:
        reg = getattr(self.s, "registry", None)
        http: httpx.AsyncClient | None = getattr(self.s, "http", None)
        urls = sorted({str(sy.prometheus_url) for sy in reg.all() if sy.prometheus_url}) if reg is not None else []
        if not urls or http is None:
            return _item("prometheus", "Monitoring (Prometheus)", UNKNOWN, "no Prometheus is configured for any system")
        timeout = self.rel.config.probe_timeout_s if self.rel else 1.5
        states, notes = [], []
        for url in urls:
            try:
                resp = await http.get(f"{url.rstrip('/')}/-/ready", timeout=timeout)
                states.append(HEALTHY if resp.status_code == 200 else UNAVAILABLE)
                notes.append(f"{url}: HTTP {resp.status_code}")
            except httpx.HTTPError as exc:
                states.append(UNAVAILABLE)
                notes.append(f"{url}: {type(exc).__name__}")
        state = _worst(states)
        brk = DEPS.view("prometheus")
        if brk["state"] != "closed" and state == HEALTHY:
            state = DEGRADED
            notes.append(f"reachable, but the circuit breaker is {brk['state']} until its next trial succeeds")
        return _item("prometheus", "Monitoring (Prometheus)", state, "; ".join(notes), breaker=brk["state"], last_data_at=brk["last_ok_at"])

    async def _executor(self) -> dict[str, Any]:
        ex = getattr(self.s, "executor", None)
        if ex is None:
            return _item("executor", "Recovery Executor", UNKNOWN, "no executor is configured: analysis only, no recovery")
        brk = DEPS.view("executor")
        try:
            await asyncio.wait_for(ex.health(), timeout=self.rel.config.probe_timeout_s if self.rel else 1.5)
        except Exception as exc:  # noqa: BLE001
            return _item("executor", "Recovery Executor", UNAVAILABLE, f"not reachable ({type(exc).__name__}): no recovery action can be carried out", breaker=brk["state"])
        if brk["state"] != "closed":
            return _item("executor", "Recovery Executor", DEGRADED, f"reachable, circuit breaker {brk['state']} until its next trial succeeds", breaker=brk["state"])
        return _item("executor", "Recovery Executor", HEALTHY, "answers its health check", breaker=brk["state"])

    # --- summary ----------------------------------------------------------------------------------------------------------------------------------

    def _summary(self, comps: list[dict[str, Any]]) -> dict[str, Any]:
        dur, approvals = getattr(self.s, "durability", None), getattr(self.s, "approvals", None)
        runs = [r for r in dur.list_runs(300) if r.finished_at is None] if dur is not None else None
        by_id = {c["id"]: c for c in comps}
        reasons = []
        for cid, why in (("database", "critical records cannot be written: no new recovery action starts"), ("executor", "recovery actions cannot be carried out: plans are not run and never reported as done"),
                         ("llm", "the model is unavailable: rule-based analysis only where it is reliable, otherwise no action"), ("prometheus", "metrics are unavailable: diagnoses without them are INCONCLUSIVE")):
            if by_id.get(cid, {}).get("state") == UNAVAILABLE:
                reasons.append({"component": cid, "effect": why})
        for name, view in DEPS.snapshot().items():
            if view["state"] == "open":
                reasons.append({"component": name, "effect": f"circuit breaker open (retry in {view['retry_in_s']}s)"})
        return {
            "degraded_mode": {"active": bool(reasons), "reasons": reasons},
            "pending_approvals": len(approvals.list("pending", 500)) if approvals is not None else None,
            "reconciliation_required": sum(1 for r in runs if r.status == "reconciliation_required") if runs is not None else None,
            "running_tasks": sum(1 for r in runs if r.status == "running") if runs is not None else None,
            "stuck_tasks": len(self.rel.store.flags(open_only=True)) if self.rel else None,
            "timed_out_total": self.rel.store.count_events("watchdog_stuck") if self.rel else None,
            "admission": self.rel.admission.snapshot() if self.rel else None,
        }
