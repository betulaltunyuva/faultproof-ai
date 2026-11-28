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
from app.tools.health import probe_system


@dataclass
class VerificationRun:
    verified: bool
    checks: list[dict[str, Any]]
    summary: str


def _is_healthy(status: SystemStatus) -> tuple[bool, list[str]]:
    problems = [f"{s.service_id}: {s.state}" for s in status.services if s.state in ("unhealthy", "unreachable")]
    if not status.verification_ok:
        latency = f" in {status.verification_latency_ms:.0f} ms" if status.verification_latency_ms is not None else ""
        problems.append(f"verification endpoint returned {status.verification_status}{latency}")
    return not problems, problems


class VerificationAgent:
    name = "verification"

    def __init__(self, system: SystemConfig, http: httpx.AsyncClient) -> None:
        self.system = system
        self._http = http

    async def run(self) -> VerificationRun:
        cfg = self.system.verification
        await asyncio.sleep(cfg.settle_s)
        started = time.monotonic()
        checks: list[dict[str, Any]] = []
        consecutive = 0
        while True:
            status = await probe_system(self._http, self.system)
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
                return VerificationRun(True, checks, f"{consecutive} consecutive healthy checks; the real transaction succeeds")
            if time.monotonic() - started >= cfg.timeout_s:
                last = checks[-1]["problems"]
                return VerificationRun(False, checks, f"still failing after {cfg.timeout_s:g}s: {', '.join(last) or 'not stable'}")
            await asyncio.sleep(cfg.interval_s)
