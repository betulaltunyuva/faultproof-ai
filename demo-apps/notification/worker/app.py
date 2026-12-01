"""Notification worker: takes notifications off the Redis queue and "delivers" them.

It runs a small HTTP server next to the consumer loop so it exposes the same ``/health``, ``/metrics``,
``/logs`` and ``/chaos`` as every other component. Every processed notification is also recorded with
the same metric names as an HTTP request (``method="JOB"``), so the platform's generic monitoring sees a
worker's jobs the way it sees a service's requests.
"""

from __future__ import annotations

import asyncio
import os
import random
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import redis.asyncio as redis
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from prometheus_client import Counter, Gauge
from redis.exceptions import RedisError

from common.observability import LATENCY, REQUESTS, ChaosConfig, JsonLogger, instrument, set_dependency_up
from common.queue import HEARTBEAT_KEY, HEARTBEAT_TTL_S, QUEUE_KEY, RECORD_TTL_S, record_key

SERVICE = os.getenv("SERVICE_NAME", "worker")
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
SEND_DELAY_S = float(os.getenv("SEND_DELAY_S", "0.02"))  # simulated time to hand a message to the provider
HEARTBEAT_INTERVAL_S = float(os.getenv("HEARTBEAT_INTERVAL_S", "1.0"))
JOB_ROUTE = "process_notification"

PROCESSED = Counter("notifications_processed_total", "Notifications handled by the worker.", ["service", "result"])
QUEUE_DEPTH = Gauge("notification_queue_depth", "Notifications waiting in the queue.", ["service"])

logger = JsonLogger(SERVICE)


def _text(value: object) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


async def process(r: redis.Redis, notification_id: str, chaos: ChaosConfig) -> bool:
    """Handle one notification; returns True when it was delivered. Raises RedisError on queue trouble."""
    started = time.perf_counter()
    key = record_key(notification_id)
    request_id = _text(await r.hget(key, "request_id") or b"")
    await r.hset(key, "status", "processing")

    await asyncio.sleep(SEND_DELAY_S + chaos.latency_ms / 1000)
    ok = True
    error = ""
    if chaos.error_rate and random.random() < chaos.error_rate:
        ok, error = False, "injected_fault"
        logger.error("injected_fault", request_id=request_id, notification_id=notification_id, path=JOB_ROUTE)

    await r.hset(
        key,
        mapping={
            "status": "sent" if ok else "failed",
            "processed_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            **({"error": error} if error else {}),
        },
    )
    await r.expire(key, RECORD_TTL_S)

    elapsed = time.perf_counter() - started
    status = "200" if ok else "500"
    REQUESTS.labels(SERVICE, "JOB", JOB_ROUTE, status).inc()
    LATENCY.labels(SERVICE, "JOB", JOB_ROUTE).observe(elapsed)
    PROCESSED.labels(SERVICE, "sent" if ok else "failed").inc()
    logger.log(
        "INFO" if ok else "ERROR",
        "notification_processed",
        request_id=request_id,
        notification_id=notification_id,
        path=JOB_ROUTE,
        status=int(status),
        duration_ms=round(elapsed * 1000, 1),
    )
    return ok


async def consume(app: FastAPI) -> None:
    """Main loop. A queue outage is logged and retried; it never ends the loop."""
    r: redis.Redis = app.state.redis
    queue_up = True
    while True:
        try:
            item = await r.brpop(QUEUE_KEY, timeout=1)
            if not queue_up:
                queue_up = True
                set_dependency_up(SERVICE, "queue", True)
                logger.info("queue_reconnected", dependency="queue")
            if item is None:
                continue
            await process(r, _text(item[1]), app.state.chaos)
        except asyncio.CancelledError:
            raise
        except RedisError as exc:
            if queue_up:
                logger.error("queue_error", dependency="queue", operation="consume", error=str(exc))
            queue_up = False
            set_dependency_up(SERVICE, "queue", False)
            await asyncio.sleep(1.0)
        except Exception as exc:  # noqa: BLE001 - one bad notification must not stop the worker
            logger.error("unhandled_exception", path=JOB_ROUTE, error=repr(exc))
            await asyncio.sleep(0.2)


async def heartbeat(app: FastAPI) -> None:
    """Tells the API (through Redis) that a worker is alive; the key expires if the worker stops."""
    r: redis.Redis = app.state.redis
    while True:
        try:
            await r.set(HEARTBEAT_KEY, datetime.now(timezone.utc).isoformat(timespec="seconds"), ex=HEARTBEAT_TTL_S)
            QUEUE_DEPTH.labels(SERVICE).set(await r.llen(QUEUE_KEY))
        except RedisError:
            pass  # the consumer loop reports queue outages
        await asyncio.sleep(HEARTBEAT_INTERVAL_S)


@asynccontextmanager
async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
    app.state.redis = redis.from_url(REDIS_URL, socket_connect_timeout=1.0, socket_timeout=5.0)
    app.state.tasks = [
        asyncio.create_task(consume(app), name="consumer"),
        asyncio.create_task(heartbeat(app), name="heartbeat"),
    ]
    logger.info("service_started", redis_url=REDIS_URL)
    yield
    for task in app.state.tasks:
        task.cancel()
    await asyncio.gather(*app.state.tasks, return_exceptions=True)
    await app.state.redis.aclose()


app = FastAPI(title="notification-worker", lifespan=lifespan)
instrument(app, logger)


@app.get("/health")
async def health() -> JSONResponse:
    consumer: asyncio.Task[None] = app.state.tasks[0]
    if consumer.done():
        logger.error("health_check_failed", error="consumer loop is not running")
        return JSONResponse({"service": SERVICE, "status": "unhealthy", "consumer": "stopped"}, status_code=503)
    try:
        await app.state.redis.ping()
    except RedisError as exc:
        set_dependency_up(SERVICE, "queue", False)
        logger.error("health_check_failed", dependency="queue", error=str(exc))
        return JSONResponse(
            {"service": SERVICE, "status": "unhealthy", "consumer": "running", "dependencies": {"queue": "down"},
             "error": str(exc)},
            status_code=503,
        )
    set_dependency_up(SERVICE, "queue", True)
    return JSONResponse({"service": SERVICE, "status": "ok", "consumer": "running", "dependencies": {"queue": "up"}})
