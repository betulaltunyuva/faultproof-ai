"""File Processing API: accepts small synthetic files, queues a job per file and reports results (read through the Result Service).

``/process-test`` is the end-to-end probe used for verification: it submits a synthetic file and waits until the worker processed it
and the Result Service reports it (the counterpart of ``/checkout-test`` and ``/notify-test``).
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Literal

import httpx
import redis.asyncio as redis
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from redis.exceptions import RedisError

from common.observability import JsonLogger, instrument, set_dependency_up
from common.queue import HEARTBEAT_KEY, JOB_TTL_S, MAX_CONTENT_CHARS, QUEUE_KEY, job_key

SERVICE = os.getenv("SERVICE_NAME", "api")
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
RESULT_URL = os.getenv("RESULT_URL", "http://localhost:8002")
TEST_TIMEOUT_S = float(os.getenv("PROCESS_TEST_TIMEOUT_S", "1.5"))  # the platform's verification client gives up after ~2 s
POLL_INTERVAL_S = 0.05

logger = JsonLogger(SERVICE)


@asynccontextmanager
async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
    app.state.redis = redis.from_url(REDIS_URL, socket_connect_timeout=1.0, socket_timeout=1.0)
    app.state.http = httpx.AsyncClient(timeout=1.0)
    logger.info("service_started", redis_url=REDIS_URL, result_url=RESULT_URL)
    yield
    await app.state.http.aclose()
    await app.state.redis.aclose()


app = FastAPI(title="file-processing-api", lifespan=lifespan)
instrument(app, logger)


class FileRequest(BaseModel):
    name: str = Field("synthetic.txt", max_length=100, pattern=r"^[A-Za-z0-9._-]+$")
    content: str = Field("hello faultproof\nsynthetic file", max_length=MAX_CONTENT_CHARS)
    operation: Literal["checksum", "wordcount"] = "checksum"


async def _enqueue(body: FileRequest, request_id: str) -> str:
    """Stores the job and queues it. Raises RedisError when the queue is unavailable."""
    r: redis.Redis = app.state.redis
    job_id = uuid.uuid4().hex[:12]
    key = job_key(job_id)
    await r.hset(
        key,
        mapping={
            "status": "queued", "name": body.name, "operation": body.operation, "content": body.content,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), "request_id": request_id,
        },
    )
    await r.expire(key, JOB_TTL_S)
    await r.lpush(QUEUE_KEY, job_id)
    return job_id


def _queue_unavailable(request_id: str, operation: str, exc: Exception) -> JSONResponse:
    set_dependency_up(SERVICE, "queue", False)
    logger.error("queue_error", request_id=request_id, dependency="queue", operation=operation, error=str(exc))
    return JSONResponse({"error": "queue_unavailable", "dependency": "queue", "detail": str(exc)}, status_code=503)


async def _result(job_id: str, request_id: str) -> tuple[int, dict]:
    """The job as the Result Service reports it. Raises httpx.HTTPError when that service cannot be reached."""
    resp = await app.state.http.get(f"{RESULT_URL}/results/{job_id}", headers={"x-request-id": request_id})
    return resp.status_code, resp.json()


@app.get("/health")
async def health() -> JSONResponse:
    r: redis.Redis = app.state.redis
    deps: dict[str, str] = {}
    try:
        await r.ping()
        deps["queue"] = "up"
        set_dependency_up(SERVICE, "queue", True)
        heartbeat = await r.exists(HEARTBEAT_KEY)
    except RedisError as exc:
        set_dependency_up(SERVICE, "queue", False)
        logger.error("health_check_failed", dependency="queue", error=str(exc))
        return JSONResponse({"service": SERVICE, "status": "unhealthy", "dependencies": {"queue": "down"}, "error": str(exc)}, status_code=503)
    deps["worker"] = "alive" if heartbeat else "no heartbeat"
    set_dependency_up(SERVICE, "worker", bool(heartbeat))
    if not heartbeat:
        logger.error("health_check_failed", dependency="worker", error="no worker heartbeat")
    try:
        probe = await app.state.http.get(f"{RESULT_URL}/health")
        result_ok = probe.status_code == 200
    except httpx.HTTPError as exc:
        result_ok = False
        logger.error("health_check_failed", dependency="result", error=type(exc).__name__)
    deps["result"] = "up" if result_ok else "down"
    set_dependency_up(SERVICE, "result", result_ok)
    if not heartbeat or not result_ok:
        return JSONResponse({"service": SERVICE, "status": "unhealthy", "dependencies": deps}, status_code=503)
    return JSONResponse({"service": SERVICE, "status": "ok", "dependencies": deps})


@app.post("/files")
async def submit_file(body: FileRequest, request: Request) -> JSONResponse:
    request_id = request.state.request_id
    try:
        job_id = await _enqueue(body, request_id)
    except RedisError as exc:
        return _queue_unavailable(request_id, "enqueue", exc)
    logger.info("job_queued", request_id=request_id, job_id=job_id, operation=body.operation)
    return JSONResponse({"id": job_id, "status": "queued"}, status_code=202)


@app.get("/files/{job_id}")
async def get_file(job_id: str, request: Request) -> JSONResponse:
    request_id = request.state.request_id
    try:
        status, body = await _result(job_id, request_id)
    except httpx.HTTPError as exc:
        set_dependency_up(SERVICE, "result", False)
        logger.error("dependency_unreachable", request_id=request_id, dependency="result", error=type(exc).__name__)
        return JSONResponse({"error": "result_service_unavailable", "dependency": "result"}, status_code=503)
    return JSONResponse(body, status_code=status)


@app.get("/process-test")
async def process_test(request: Request) -> JSONResponse:
    """Synthetic transaction: api -> queue -> worker -> result service. Succeeds only when the result is really there."""
    request_id = request.state.request_id
    started = time.perf_counter()
    try:
        job_id = await _enqueue(FileRequest(name="probe.txt", content="faultproof end-to-end probe", operation="checksum"), request_id)
    except RedisError as exc:
        return _queue_unavailable(request_id, "process-test", exc)
    deadline = started + TEST_TIMEOUT_S
    status = "queued"
    while time.perf_counter() < deadline:
        try:
            code, body = await _result(job_id, request_id)
        except httpx.HTTPError as exc:
            logger.error("dependency_unreachable", request_id=request_id, dependency="result", job_id=job_id, error=type(exc).__name__)
            return JSONResponse({"ok": False, "error": "result_service_unavailable", "upstream": "result", "id": job_id}, status_code=503)
        status = body.get("status", "missing") if code == 200 else "missing"
        if status in {"done", "failed"}:
            break
        await asyncio.sleep(POLL_INTERVAL_S)
    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    if status == "done":
        return JSONResponse({"ok": True, "id": job_id, "request_id": request_id, "processing_ms": elapsed_ms})
    if status == "failed":
        logger.error("upstream_error", request_id=request_id, dependency="worker", job_id=job_id, upstream_status=500, error="worker reported the job as failed")
        return JSONResponse({"ok": False, "error": "job_failed", "id": job_id, "upstream": "worker"}, status_code=502)
    logger.error("dependency_unreachable", request_id=request_id, dependency="worker", job_id=job_id, error=f"job still '{status}' after {TEST_TIMEOUT_S:g}s")
    return JSONResponse({"ok": False, "error": "job_not_processed", "id": job_id, "upstream": "worker", "status": status}, status_code=504)
