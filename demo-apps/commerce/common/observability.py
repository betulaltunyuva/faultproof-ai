"""Shared instrumentation for the demo microservices.

Every service gets the same four things, so the agents can treat them uniformly:

* structured JSON logs, each record carrying a stable evidence id (e.g. ``inventory-LOG-42``)
  and kept in a ring buffer exposed at ``GET /logs``;
* Prometheus metrics at ``GET /metrics``;
* request-id propagation (``x-request-id``) so one checkout can be followed across services;
* a fault-injection switch at ``/chaos`` (error rate, added latency, a resource leak in the business code) used by experiments;
* release information and rollback at ``/release`` (see ``common/release.py``); memory usage / limit gauges.
"""

from __future__ import annotations

import asyncio
import collections
import itertools
import json
import os
import random
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from pydantic import BaseModel, Field

from common.release import attach_release
from common.tracing import current_trace_id, setup_tracing

SERVICE_NAME = os.getenv("SERVICE_NAME", "unknown")
INFRA_PATHS = frozenset({"/health", "/metrics", "/logs", "/chaos", "/release", "/release/rollback", "/resources"})
LOG_BUFFER_SIZE = int(os.getenv("LOG_BUFFER_SIZE", "500"))

REQUESTS = Counter(
    "http_requests_total",
    "HTTP requests handled, by route and status code.",
    ["service", "method", "route", "status"],
)
LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency.",
    ["service", "method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
)
DEPENDENCY_UP = Gauge(
    "dependency_up",
    "1 if the last health probe of a direct dependency succeeded, else 0.",
    ["service", "dependency"],
)
CHAOS_ACTIVE = Gauge(
    "chaos_active",
    "1 while fault injection is enabled on this service.",
    ["service"],
)


MEMORY_USAGE = Gauge("app_memory_usage_bytes", "Memory used by this service's container (cgroup), falling back to the process resident set.", ["service"])
MEMORY_LIMIT = Gauge("app_memory_limit_bytes", "Memory limit of this service's container (NaN when it has none).", ["service"])


def _read_int(path: str) -> int | None:
    try:
        raw = open(path, encoding="utf-8").read().strip()
        return int(raw) if raw.isdigit() else None
    except OSError:
        return None


def memory_usage_bytes() -> float:
    used = _read_int("/sys/fs/cgroup/memory.current") or _read_int("/sys/fs/cgroup/memory/memory.usage_in_bytes")
    if used is not None:
        return float(used)
    try:  # no cgroup files (running outside Docker): resident set of this process
        return float(int(open("/proc/self/statm", encoding="utf-8").read().split()[1]) * os.sysconf("SC_PAGE_SIZE"))
    except (OSError, ValueError, AttributeError):
        return float("nan")


def memory_limit_bytes() -> float:
    limit = _read_int("/sys/fs/cgroup/memory.max") or _read_int("/sys/fs/cgroup/memory/memory.limit_in_bytes")
    if limit is None or limit >= 1 << 60:  # "max" / unlimited
        return float(os.getenv("APP_MEMORY_LIMIT_BYTES", "nan"))
    return float(limit)


class JsonLogger:
    """Writes one JSON object per line to stdout and keeps the latest records in memory."""

    def __init__(self, service: str, capacity: int = LOG_BUFFER_SIZE) -> None:
        self.service = service
        self._records: collections.deque[dict[str, Any]] = collections.deque(maxlen=capacity)
        self._counter = itertools.count(1)
        self._lock = threading.Lock()

    def log(self, level: str, event: str, **fields: Any) -> dict[str, Any]:
        with self._lock:
            record = {
                "id": f"{self.service}-LOG-{next(self._counter)}",
                "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "service": self.service,
                "level": level,
                "event": event,
                **fields,
            }
            self._records.append(record)
        sys.stdout.write(json.dumps(record, default=str) + "\n")
        sys.stdout.flush()
        return record

    def info(self, event: str, **fields: Any) -> dict[str, Any]:
        return self.log("INFO", event, **fields)

    def warning(self, event: str, **fields: Any) -> dict[str, Any]:
        return self.log("WARNING", event, **fields)

    def error(self, event: str, **fields: Any) -> dict[str, Any]:
        return self.log("ERROR", event, **fields)

    def records(self, limit: int, min_level: str | None = None) -> list[dict[str, Any]]:
        order = {"DEBUG": 0, "INFO": 1, "WARNING": 2, "ERROR": 3}
        with self._lock:
            items = list(self._records)
        if min_level:
            threshold = order.get(min_level.upper(), 0)
            items = [r for r in items if order.get(r["level"], 0) >= threshold]
        return items[-limit:]


class ChaosConfig(BaseModel):
    error_rate: float = Field(0.0, ge=0.0, le=1.0, description="Fraction of requests answered with HTTP 500.")
    latency_ms: int = Field(0, ge=0, le=30_000, description="Delay added to every business request.")
    leak_per_request: int = Field(
        0, ge=0, le=100_000,
        description="Resource a service's business code leaks on every request (a code defect trigger, in memory only: a restart clears it). "
        "inventory: Redis connections taken from the pool and never returned; order: KB of memory kept forever.",
    )

    @property
    def active(self) -> bool:
        return self.error_rate > 0 or self.latency_ms > 0 or self.leak_per_request > 0


def new_request_id() -> str:
    return uuid.uuid4().hex[:12]


def instrument(app: FastAPI, logger: JsonLogger) -> None:
    """Attach logging, metrics, request ids and fault injection to ``app``."""

    chaos = ChaosConfig()
    app.state.chaos = chaos
    app.state.logger = logger
    CHAOS_ACTIVE.labels(logger.service).set(0)
    MEMORY_USAGE.labels(logger.service).set_function(memory_usage_bytes)
    MEMORY_LIMIT.labels(logger.service).set_function(memory_limit_bytes)
    attach_release(app, logger.service, logger)

    @app.middleware("http")
    async def observe(request: Request, call_next):  # type: ignore[no-untyped-def]
        path = request.url.path
        request_id = request.headers.get("x-request-id") or new_request_id()
        request.state.request_id = request_id
        started = time.perf_counter()

        if path in INFRA_PATHS:
            response = await call_next(request)
            response.headers["x-request-id"] = request_id
            return response

        current: ChaosConfig = app.state.chaos
        if current.latency_ms:
            await asyncio.sleep(current.latency_ms / 1000)

        if current.error_rate and random.random() < current.error_rate:
            logger.error("injected_fault", request_id=request_id, path=path, trace_id=current_trace_id())
            response: Response = JSONResponse({"error": "injected_fault"}, status_code=500)
        else:
            try:
                response = await call_next(request)
            except Exception as exc:  # noqa: BLE001 - we want every crash in the logs
                logger.error("unhandled_exception", request_id=request_id, path=path, error=repr(exc))
                response = JSONResponse({"error": "internal_error"}, status_code=500)

        elapsed = time.perf_counter() - started
        route = request.scope.get("route")
        route_path = getattr(route, "path", path)
        REQUESTS.labels(logger.service, request.method, route_path, str(response.status_code)).inc()
        LATENCY.labels(logger.service, request.method, route_path).observe(elapsed)
        level = "ERROR" if response.status_code >= 500 else "INFO"
        logger.log(
            level,
            "request_completed",
            request_id=request_id,
            method=request.method,
            path=path,
            status=response.status_code,
            duration_ms=round(elapsed * 1000, 1),
            trace_id=current_trace_id(),
        )
        response.headers["x-request-id"] = request_id
        return response

    @app.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/logs", tags=["observability"])
    async def logs(limit: int = 100, level: str | None = None) -> dict[str, Any]:
        limit = max(1, min(limit, LOG_BUFFER_SIZE))
        return {"service": logger.service, "records": logger.records(limit, level)}

    @app.get("/chaos", tags=["chaos"])
    async def get_chaos() -> ChaosConfig:
        return app.state.chaos

    @app.post("/chaos", tags=["chaos"])
    async def set_chaos(config: ChaosConfig) -> ChaosConfig:
        app.state.chaos = config
        CHAOS_ACTIVE.labels(logger.service).set(1 if config.active else 0)
        logger.warning("chaos_enabled", error_rate=config.error_rate, latency_ms=config.latency_ms, leak_per_request=config.leak_per_request)
        return config

    @app.delete("/chaos", tags=["chaos"])
    async def clear_chaos() -> ChaosConfig:
        app.state.chaos = ChaosConfig()
        CHAOS_ACTIVE.labels(logger.service).set(0)
        logger.info("chaos_cleared")
        return app.state.chaos

    # Last: the tracing middleware must wrap the ones above so the active span exists inside them.
    setup_tracing(app, logger.service)


def set_dependency_up(service: str, dependency: str, up: bool) -> None:
    DEPENDENCY_UP.labels(service, dependency).set(1 if up else 0)
