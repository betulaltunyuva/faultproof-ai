"""Fault drivers: the only code that actually breaks (and repairs) the demo system.

``FaultDriver`` is a small interface so tests use a fake and never touch Docker. ``DockerFaultDriver`` is the real one:
it uses the ``docker`` CLI only for ``stop`` / ``start`` of containers the scenario names (the lab checks that each is a
container of the system definition), the demo services' own ``/chaos`` endpoints, and Toxiproxy's HTTP API.
"""

from __future__ import annotations

import subprocess
from typing import Protocol

import httpx

from app.chaos.models import LabFault


class DriverError(RuntimeError):
    pass


class FaultDriver(Protocol):
    def inject(self, fault: LabFault) -> None: ...

    def clear(self, fault: LabFault) -> None: ...

    def system_healthy(self, system_id: str) -> bool: ...

    def fault_active(self, fault: LabFault) -> bool | None:
        """Is this injected fault still in effect right now? None = cannot tell."""
        ...


class DockerFaultDriver:
    def __init__(self, healthy_urls: dict[str, str], toxiproxy_url: str | None = None, max_latency_s: float | None = None) -> None:
        self._healthy_urls = healthy_urls
        self._toxiproxy = toxiproxy_url.rstrip("/") if toxiproxy_url else None
        self._max_latency_s = max_latency_s

    # --- docker ---
    @staticmethod
    def _docker(*args: str) -> None:
        proc = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            raise DriverError(f"docker {args[0]} failed: {proc.stderr.strip()[:200]}")

    # --- toxiproxy ---
    def _proxy_api(self) -> str:
        if not self._toxiproxy:
            raise DriverError("Toxiproxy is not configured (FAULTPROOF_TOXIPROXY_URL)")
        return self._toxiproxy

    def inject(self, fault: LabFault) -> None:
        if fault.type == "stop_container":
            self._docker("stop", fault.container or "")
        elif fault.type == "chaos":
            httpx.post(
                f"{fault.service_url}/chaos",
                json={"error_rate": fault.error_rate, "latency_ms": fault.latency_ms},
                timeout=5.0,
            ).raise_for_status()
        else:
            attributes = {"latency": fault.latency_ms} if fault.toxic == "latency" else {"timeout": 0} if fault.toxic == "timeout" else {}
            httpx.post(
                f"{self._proxy_api()}/proxies/{fault.proxy}/toxics",
                json={"name": f"lab_{fault.toxic}", "type": fault.toxic, "stream": "downstream", "toxicity": 1.0, "attributes": attributes},
                timeout=5.0,
            ).raise_for_status()

    def clear(self, fault: LabFault) -> None:
        """Undo one fault. Safe to call when it was never applied."""
        if fault.type == "stop_container":
            self._docker("start", fault.container or "")
        elif fault.type == "chaos":
            httpx.delete(f"{fault.service_url}/chaos", timeout=5.0)
        else:
            resp = httpx.delete(f"{self._proxy_api()}/proxies/{fault.proxy}/toxics/lab_{fault.toxic}", timeout=5.0)
            if resp.status_code not in (204, 404):
                raise DriverError(f"toxiproxy returned HTTP {resp.status_code}")

    def fault_active(self, fault: LabFault) -> bool | None:
        try:
            if fault.type == "stop_container":
                proc = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", fault.container or ""], capture_output=True, text=True, timeout=20)
                return None if proc.returncode != 0 else proc.stdout.strip() != "true"
            if fault.type == "chaos":
                state = httpx.get(f"{fault.service_url}/chaos", timeout=5.0).json()
                return bool(state.get("error_rate") or state.get("latency_ms"))
            return httpx.get(f"{self._proxy_api()}/proxies/{fault.proxy}/toxics/lab_{fault.toxic}", timeout=5.0).status_code == 200
        except (httpx.HTTPError, ValueError, OSError, subprocess.SubprocessError, DriverError):
            return None

    def system_healthy(self, system_id: str) -> bool:
        """Several real transactions must succeed (and be fast enough if a latency limit is set)."""
        import time

        url = self._healthy_urls.get(system_id)
        if url is None:
            return False
        try:
            with httpx.Client(timeout=6.0) as client:
                for _ in range(3):
                    started = time.perf_counter()
                    if client.get(url).status_code != 200:
                        return False
                    if self._max_latency_s is not None and time.perf_counter() - started > self._max_latency_s:
                        return False
        except httpx.HTTPError:
            return False
        return True
