"""Notification API: accepts notifications and puts them on a Redis queue for the worker.

``/notify-test`` is the end-to-end probe used for verification: it sends a test notification and waits
until the worker has really processed it (the counterpart of commerce's ``/checkout-test``).
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Literal

import redis.asyncio as redis
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from redis.exceptions import RedisError

from common.observability import JsonLogger, instrument, set_dependency_up
from common.queue import HEARTBEAT_KEY, QUEUE_KEY, RECORD_TTL_S, record_key

SERVICE = os.getenv("SERVICE_NAME", "api")
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
# The platform's verification client gives up after ~2s, so the probe must answer sooner than that.
NOTIFY_TEST_TIMEOUT_S = float(os.getenv("NOTIFY_TEST_TIMEOUT_S", "1.5"))
POLL_INTERVAL_S = 0.05

logger = JsonLogger(SERVICE)


@asynccontextmanager
async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
    app.state.redis = redis.from_url(REDIS_URL, socket_connect_timeout=1.0, socket_timeout=1.0)
    logger.info("service_started", redis_url=REDIS_URL)
    yield
    await app.state.redis.aclose()


app = FastAPI(title="notification-api", lifespan=lifespan)
instrument(app, logger)


class NotificationRequest(BaseModel):
    recipient: str = Field("user@example.com", max_length=200)
    channel: Literal["email", "sms", "push"] = "email"
    message: str = Field("hello", max_length=1000)


async def _enqueue(body: NotificationRequest, request_id: str) -> str:
    """Stores the notification and queues it. Raises RedisError when the queue is unavailable."""
    r: redis.Redis = app.state.redis
    notification_id = uuid.uuid4().hex[:12]
    created = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
    key = record_key(notification_id)
    await r.hset(
        key,
        mapping={
            "status": "queued",
            "recipient": body.recipient,
            "channel": body.channel,
            "message": body.message,
            "created_at": created,
            "request_id": request_id,
        },
    )
    await r.expire(key, RECORD_TTL_S)
    await r.lpush(QUEUE_KEY, notification_id)
    return notification_id


def _queue_unavailable(request_id: str, operation: str, exc: Exception) -> JSONResponse:
    set_dependency_up(SERVICE, "queue", False)
    logger.error("queue_error", request_id=request_id, dependency="queue", operation=operation, error=str(exc))
    return JSONResponse({"error": "queue_unavailable", "dependency": "queue", "detail": str(exc)}, status_code=503)


@app.get("/health")
async def health() -> JSONResponse:
    r: redis.Redis = app.state.redis
    try:
        await r.ping()
        heartbeat = await r.exists(HEARTBEAT_KEY)
    except RedisError as exc:
        set_dependency_up(SERVICE, "queue", False)
        logger.error("health_check_failed", dependency="queue", error=str(exc))
        return JSONResponse(
            {"service": SERVICE, "status": "unhealthy", "dependencies": {"queue": "down"}, "error": str(exc)},
            status_code=503,
        )
    set_dependency_up(SERVICE, "queue", True)
    if not heartbeat:
        # The queue works but nobody is consuming it: notifications would pile up unprocessed.
        set_dependency_up(SERVICE, "worker", False)
        logger.error("health_check_failed", dependency="worker", error="no worker heartbeat")
        return JSONResponse(
            {"service": SERVICE, "status": "unhealthy", "dependencies": {"queue": "up", "worker": "no heartbeat"}},
            status_code=503,
        )
    set_dependency_up(SERVICE, "worker", True)
    return JSONResponse({"service": SERVICE, "status": "ok", "dependencies": {"queue": "up", "worker": "alive"}})


@app.post("/notifications")
async def create_notification(body: NotificationRequest, request: Request) -> JSONResponse:
    request_id = request.state.request_id
    try:
        notification_id = await _enqueue(body, request_id)
    except RedisError as exc:
        return _queue_unavailable(request_id, "enqueue", exc)
    logger.info("notification_queued", request_id=request_id, notification_id=notification_id, channel=body.channel)
    return JSONResponse({"id": notification_id, "status": "queued"}, status_code=202)


@app.get("/notifications/{notification_id}")
async def get_notification(notification_id: str, request: Request) -> JSONResponse:
    try:
        record = await app.state.redis.hgetall(record_key(notification_id))
    except RedisError as exc:
        return _queue_unavailable(request.state.request_id, "read", exc)
    if not record:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return JSONResponse({"id": notification_id, **{_text(k): _text(v) for k, v in record.items()}})


def _text(value: object) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


@app.get("/notify-test")
async def notify_test(request: Request) -> JSONResponse:
    """Synthetic transaction: api -> queue -> worker. Succeeds only when the worker really processed it."""
    request_id = request.state.request_id
    started = time.perf_counter()
    try:
        notification_id = await _enqueue(NotificationRequest(message="faultproof end-to-end test"), request_id)
        deadline = started + NOTIFY_TEST_TIMEOUT_S
        status = "queued"
        while time.perf_counter() < deadline:
            raw = await app.state.redis.hget(record_key(notification_id), "status")
            status = _text(raw) if raw else "missing"
            if status in {"sent", "failed"}:
                break
            await asyncio.sleep(POLL_INTERVAL_S)
    except RedisError as exc:
        return _queue_unavailable(request_id, "notify-test", exc)

    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    if status == "sent":
        return JSONResponse({"ok": True, "id": notification_id, "request_id": request_id, "processing_ms": elapsed_ms})

    if status == "failed":
        logger.error(
            "upstream_error",
            request_id=request_id,
            dependency="worker",
            notification_id=notification_id,
            upstream_status=500,
            error="worker reported the notification as failed",
        )
        return JSONResponse(
            {"ok": False, "error": "notification_failed", "id": notification_id, "upstream": "worker"},
            status_code=502,
        )
    logger.error(
        "dependency_unreachable",
        request_id=request_id,
        dependency="worker",
        notification_id=notification_id,
        error=f"notification still '{status}' after {NOTIFY_TEST_TIMEOUT_S:g}s",
    )
    return JSONResponse(
        {"ok": False, "error": "notification_not_processed", "id": notification_id, "upstream": "worker",
         "status": status},
        status_code=504,
    )
