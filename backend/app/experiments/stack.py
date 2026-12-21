"""Helpers the experiment runner uses to drive the real Docker demo system.

This is test-harness code (it injects faults and resets the system); the agents never use it.
"""

from __future__ import annotations

import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx
import yaml

from app.experiments.scenarios import Scenario

GATEWAY = "http://127.0.0.1:8100"
PROMETHEUS = "http://127.0.0.1:9090"
SERVICE_BASES = ["http://127.0.0.1:8100", "http://127.0.0.1:8101", "http://127.0.0.1:8102"]


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def docker(*args: str, check: bool = True) -> str:
    proc = subprocess.run(["docker", *args], capture_output=True, text=True, stdin=subprocess.DEVNULL)  # see chaos/driver.py
    if check and proc.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def container_running(name: str) -> bool:
    return docker("inspect", "-f", "{{.State.Running}}", name, check=False) == "true"


def wait_until(predicate: Callable[[], Any], timeout_s: float, step_s: float = 2.0) -> Any:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(step_s)
    return None


def terminate(proc: subprocess.Popen) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()


def http_ok(url: str) -> bool:
    try:
        return httpx.get(url, timeout=3.0).status_code == 200
    except httpx.HTTPError:
        return False


def prometheus_5xx_quiet() -> bool:
    """True when no 5xx response was counted in the last 30s (old errors cannot trigger a new incident)."""
    try:
        result = httpx.get(
            f"{PROMETHEUS}/api/v1/query",
            params={"query": 'sum(increase(http_requests_total{status=~"5.."}[30s]))'},
            timeout=3.0,
        ).json()["data"]["result"]
        return not result or float(result[0]["value"][1]) < 0.5
    except (httpx.HTTPError, KeyError, ValueError):
        return False


def prometheus_latency_quiet() -> bool:
    """True when the p95 latency of every service has returned to normal (injected latency left the window)."""
    try:
        result = httpx.get(
            f"{PROMETHEUS}/api/v1/query",
            params={"query": "histogram_quantile(0.95, sum by (service, le) (rate(http_request_duration_seconds_bucket[30s])))"},
            timeout=3.0,
        ).json()["data"]["result"]
        return all(not (v := float(r["value"][1])) or v != v or v < 0.5 for r in result)  # NaN-safe
    except (httpx.HTTPError, KeyError, ValueError):
        return False


def chaos_is_clear() -> bool:
    try:
        for base in SERVICE_BASES:
            state = httpx.get(f"{base}/chaos", timeout=3.0).json()
            if state.get("error_rate") or state.get("latency_ms") or state.get("leak_per_request"):
                return False
        return True
    except httpx.HTTPError:
        return False


def reset_system(traffic_for_quiet_check: bool = False) -> bool:
    """Redis running, /chaos cleared everywhere, checkout works, old errors out of the metric window."""
    if not container_running("demo-redis"):
        docker("start", "demo-redis")
    for base in SERVICE_BASES:
        try:
            httpx.delete(f"{base}/chaos", timeout=3.0)
        except httpx.HTTPError:
            pass
    # Warm the system up with real checkouts until they are both successful and fast. A just-restarted
    # Redis answers the first requests slowly; checking only the status code let that slowness leak into
    # the next run's warm-up, where it opened an incident before any fault was injected.
    ready = wait_until(lambda: system_is_healthy(checks=5, spacing_s=0.5, max_latency_s=0.5), 90, 3.0)
    quiet = wait_until(lambda: prometheus_5xx_quiet() and prometheus_latency_quiet(), 150, 3.0)
    return bool(ready and quiet and chaos_is_clear() and container_running("demo-redis"))


def inject_fault(scenario: Scenario) -> None:
    inject = scenario.inject
    if inject.type == "stop_container":
        docker("stop", inject.container)  # type: ignore[arg-type]
    elif inject.type == "chaos":
        httpx.post(
            f"{inject.service_url}/chaos",
            json={"error_rate": inject.error_rate, "latency_ms": inject.latency_ms},
            timeout=5.0,
        ).raise_for_status()


def system_is_healthy(checks: int = 5, spacing_s: float = 1.0, max_latency_s: float | None = None) -> bool:
    """Independent check, separate from any agent: several real checkout transactions must all succeed.

    With ``max_latency_s`` each transaction must also be fast enough: a latency fault still answers 200,
    so "it succeeded" alone would call a slow system healthy.
    """
    try:
        # One kept-alive connection: on Windows a *new* connection through Docker Desktop's port proxy
        # alone costs 0.2-0.6 s, which would be measured as service latency. The first, untimed
        # request opens the connection (it must still succeed).
        with httpx.Client(timeout=6.0) as client:
            if client.get(f"{GATEWAY}/checkout-test").status_code != 200:
                return False
            for i in range(checks):
                started = time.perf_counter()
                if client.get(f"{GATEWAY}/checkout-test").status_code != 200:
                    return False
                if max_latency_s is not None and time.perf_counter() - started > max_latency_s:
                    return False
                if i < checks - 1:
                    time.sleep(spacing_s)
    except httpx.HTTPError:
        return False
    return True


def write_systems_copy(target: Path, source: Path, max_recovery_attempts: int, verify_timeout_s: float) -> Path:
    """Copy of systems/ with the scenario's recovery limit and a shorter verification timeout."""
    target.mkdir(parents=True, exist_ok=True)
    for path in source.glob("*.yaml"):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        data.setdefault("safety", {})["max_recovery_attempts"] = max_recovery_attempts
        data["verification"]["timeout_s"] = verify_timeout_s
        (target / path.name).write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return target
