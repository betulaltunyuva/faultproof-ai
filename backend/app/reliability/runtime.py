"""In-process runtime state: which stage of which incident last showed progress, and how each dependency has been behaving (circuit breakers).

Low-level code (model calls, Prometheus queries, executor calls, verification probes) reports into two module-level singletons through three tiny
functions. Nothing here can fail a call by itself except an OPEN breaker, which refuses a call that would only add load to a dependency that is down.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, TypeVar

T = TypeVar("T")
_CURRENT: ContextVar[str | None] = ContextVar("faultproof_current_incident", default=None)
_KEY = re.compile(r"AIza[0-9A-Za-z_\-]{20,}|(?i:bearer)\s+[A-Za-z0-9._\-]{16,}")


def scrub(text: str, limit: int = 300) -> str:
    """Nothing that looks like a key or token is ever stored or shown."""
    return _KEY.sub("[redacted]", str(text))[:limit]


def _iso(wall: float | None) -> str | None:
    return datetime.fromtimestamp(wall, timezone.utc).isoformat(timespec="seconds") if wall else None


# --- progress ----------------------------------------------------------------------------------------------------------------------------


@dataclass
class StageClock:
    stage: str
    since: float
    last_beat: float
    beats: int = 0


class ProgressTracker:
    """Per incident: the stage being worked on and the last moment anything in it showed life."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = self._default_clock = clock
        self._stages: dict[str, StageClock] = {}
        self.watcher_beat: float | None = None

    def reset(self) -> None:
        self._stages.clear()
        self.watcher_beat = None
        self._clock = self._default_clock

    def enter(self, incident_id: str, stage: str) -> None:
        now = self._clock()
        self._stages[incident_id] = StageClock(stage, now, now)
        _CURRENT.set(incident_id)

    def leave(self, incident_id: str) -> None:
        cur = self._stages.get(incident_id)
        if cur is not None:
            cur.last_beat = self._clock()  # finishing a stage is progress too
            cur.stage = "between_stages"

    def forget(self, incident_id: str) -> None:
        self._stages.pop(incident_id, None)

    def beat(self, incident_id: str | None = None) -> None:
        cur = self._stages.get(incident_id or _CURRENT.get() or "")
        if cur is not None:
            cur.last_beat, cur.beats = self._clock(), cur.beats + 1

    def info(self, incident_id: str) -> StageClock | None:
        return self._stages.get(incident_id)

    def idle_s(self, incident_id: str) -> float | None:
        cur = self._stages.get(incident_id)
        return None if cur is None else max(0.0, self._clock() - cur.last_beat)

    def watcher_alive(self, within_s: float) -> bool | None:
        """None = the watcher never ran in this process (not 'dead': not applicable)."""
        return None if self.watcher_beat is None else (self._clock() - self.watcher_beat) <= within_s


PROGRESS = ProgressTracker()


def beat() -> None:
    PROGRESS.beat()


# --- dependencies and circuit breakers ----------------------------------------------------------------------------------------------------


@dataclass
class DepState:
    name: str
    state: str = "closed"  # closed | open | half_open
    failures: int = 0
    opened_at: float = 0.0
    opened_wall: float | None = None  # wall-clock time it opened: what survives a restart (monotonic clocks do not)
    cooldown_s: float = 30.0
    trial_at: float | None = None
    last_ok_wall: float | None = None
    last_fail_wall: float | None = None
    last_error_kind: str | None = None
    ok_count: int = 0
    fail_count: int = 0
    opened_count: int = 0
    notes: list[str] = field(default_factory=list)


class DependencyTracker:
    """Closed -> (N consecutive failures) -> open -> (cooldown) -> half-open: ONE trial call -> success closes, failure reopens with a longer cooldown."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time) -> None:
        self._clock, self._wall = clock, wall
        self._deps: dict[str, DepState] = {}
        self.threshold, self.base_cooldown, self.max_cooldown = 3, 30.0, 300.0
        self.on_event: Callable[[str, str, str], None] | None = None  # (kind, component, detail)
        self.on_change: Callable[[dict[str, Any]], None] | None = None  # persists a breaker whenever its state or failure streak changes

    def configure(self, threshold: int, cooldown_s: float, max_cooldown_s: float) -> None:
        self.threshold, self.base_cooldown, self.max_cooldown = threshold, cooldown_s, max_cooldown_s

    def reset(self) -> None:
        self._deps.clear()
        self.on_event = None
        self.on_change = None
        self.threshold, self.base_cooldown, self.max_cooldown = 3, 30.0, 300.0

    def _dep(self, name: str) -> DepState:
        if name not in self._deps:
            self._deps[name] = DepState(name, cooldown_s=self.base_cooldown)
        return self._deps[name]

    def _emit(self, kind: str, name: str, detail: str) -> None:
        if self.on_event is not None:
            try:
                self.on_event(kind, name, detail)
            except Exception:  # noqa: BLE001 - bookkeeping never fails a call
                pass

    def _persist(self, d: DepState) -> None:
        if self.on_change is not None:
            try:
                self.on_change(self.export(d.name))
            except Exception:  # noqa: BLE001 - bookkeeping never fails a call
                pass

    def export(self, name: str) -> dict[str, Any]:
        """What a restart needs to know about one breaker (wall-clock times only)."""
        d = self._dep(name)
        return {"name": d.name, "state": d.state, "failures": d.failures, "opened_wall": d.opened_wall, "cooldown_s": d.cooldown_s,
                "opened_count": d.opened_count, "last_fail_wall": d.last_fail_wall, "last_error_kind": d.last_error_kind, "last_ok_wall": d.last_ok_wall}

    def restore(self, saved: list[dict[str, Any]]) -> list[str]:
        """Take over the breakers of the previous process. An open breaker stays open for the REST of its cooldown (time spent down
        counts); after that, ONE trial call as usual (also when a trial was in flight when the process died: half-open is never
        written, so it is restored as open and its cooldown is already over). Returns the restored open ones."""
        now, wall = self._clock(), self._wall()
        opened: list[str] = []
        for row in saved:
            d = self._dep(row["name"])
            d.failures, d.opened_count = int(row.get("failures") or 0), int(row.get("opened_count") or 0)
            d.last_fail_wall, d.last_error_kind, d.last_ok_wall = row.get("last_fail_wall"), row.get("last_error_kind"), row.get("last_ok_wall")
            if row.get("state") in ("open", "half_open") and row.get("opened_wall") is not None:
                d.state, d.trial_at, d.opened_wall = "open", None, float(row["opened_wall"])
                d.cooldown_s = min(self.max_cooldown, max(self.base_cooldown, float(row.get("cooldown_s") or self.base_cooldown)))
                d.opened_at = now - max(0.0, wall - d.opened_wall)
                opened.append(d.name)
                self._emit("breaker_restored", d.name, f"open before the restart ({d.last_error_kind}); next trial in {max(0.0, d.cooldown_s - (now - d.opened_at)):.0f}s")
        return opened

    def allow(self, name: str) -> bool:
        d = self._dep(name)
        now = self._clock()
        if d.state == "closed":
            return True
        if d.state == "open":
            if now - d.opened_at >= d.cooldown_s:
                d.state, d.trial_at = "half_open", now
                self._emit("breaker_half_open", name, f"cooldown of {d.cooldown_s:.0f}s over: one trial call is allowed")
                return True
            return False
        if d.trial_at is not None and now - d.trial_at >= d.cooldown_s:  # the trial never reported back: allow another
            d.trial_at = now
            return True
        return False  # half-open with a trial in flight

    def success(self, name: str) -> None:
        d = self._dep(name)
        changed = d.failures > 0 or d.state != "closed"  # an ordinary success of a healthy dependency writes nothing
        d.ok_count += 1
        d.last_ok_wall = self._wall()
        d.failures = 0
        if d.state != "closed":
            d.state, d.cooldown_s, d.trial_at = "closed", self.base_cooldown, None
            self._emit("breaker_closed", name, "the dependency answers again: calls resume")
        if changed:
            self._persist(d)

    def failure(self, name: str, kind: str = "error") -> None:
        d = self._dep(name)
        d.fail_count += 1
        d.failures += 1
        d.last_fail_wall, d.last_error_kind = self._wall(), scrub(kind, 60)
        now = self._clock()
        if d.state == "half_open":
            d.state, d.opened_at, d.opened_wall, d.trial_at = "open", now, self._wall(), None
            d.cooldown_s = min(self.max_cooldown, d.cooldown_s * 2)
            self._emit("breaker_reopened", name, f"the trial call failed ({d.last_error_kind}); next trial in {d.cooldown_s:.0f}s")
        elif d.state == "closed" and d.failures >= self.threshold:
            d.state, d.opened_at, d.opened_wall, d.cooldown_s = "open", now, self._wall(), self.base_cooldown
            d.opened_count += 1
            self._emit("breaker_opened", name, f"{d.failures} consecutive failures ({d.last_error_kind}); calls are refused for {d.cooldown_s:.0f}s")
        self._persist(d)

    def view(self, name: str) -> dict[str, Any]:
        d = self._dep(name)
        retry_in = max(0.0, d.cooldown_s - (self._clock() - d.opened_at)) if d.state == "open" else None
        return {"name": name, "state": d.state, "consecutive_failures": d.failures, "last_ok_at": _iso(d.last_ok_wall), "last_failure_at": _iso(d.last_fail_wall),
                "last_error_kind": d.last_error_kind, "ok_count": d.ok_count, "fail_count": d.fail_count, "times_opened": d.opened_count, "retry_in_s": round(retry_in, 1) if retry_in is not None else None}

    def snapshot(self) -> dict[str, dict[str, Any]]:
        return {n: self.view(n) for n in sorted(self._deps)}

    def last_ok(self, name: str) -> str | None:
        return _iso(self._dep(name).last_ok_wall)


DEPS = DependencyTracker()


async def bounded_retry(call: Callable[[], Awaitable[T]], *, dep: str | None = None, attempts: int = 3, base_s: float = 0.2, retry_on: tuple[type[BaseException], ...] = (Exception,),
                        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> T:
    """Transient failures of IDEMPOTENT READS only (never a recovery action): a few attempts with growing pauses, stopping at once if the breaker is open."""
    last: BaseException | None = None
    for n in range(max(1, attempts)):
        if dep is not None and not DEPS.allow(dep):
            raise last or RuntimeError(f"the circuit breaker of '{dep}' is open")
        try:
            return await call()
        except retry_on as exc:
            last = exc
            if n + 1 < attempts:
                await sleep(base_s * (2 ** n))
    assert last is not None
    raise last
