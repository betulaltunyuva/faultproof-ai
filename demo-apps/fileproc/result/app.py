"""Result Service: the read side of file processing. It reports the state and result of a job (it never processes anything)."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

import redis.asyncio as redis
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError

from common.observability import JsonLogger, instrument, set_dependency_up
from common.queue import job_key

SERVICE = os.getenv("SERVICE_NAME", "result")
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
PUBLIC_FIELDS = ("status", "name", "operation", "result", "error", "created_at", "processed_at")

logger = JsonLogger(SERVICE)


@asynccontextmanager
async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
    app.state.redis = redis.from_url(REDIS_URL, socket_connect_timeout=1.0, socket_timeout=1.0)
    logger.info("service_started", redis_url=REDIS_URL)
    yield
    await app.state.redis.aclose()


app = FastAPI(title="result-service", lifespan=lifespan)
instrument(app, logger)


def _text(value: object) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


@app.get("/health")
async def health() -> JSONResponse:
    try:
        await app.state.redis.ping()
    except RedisError as exc:
        set_dependency_up(SERVICE, "queue", False)
        logger.error("health_check_failed", dependency="queue", error=str(exc))
        return JSONResponse({"service": SERVICE, "status": "unhealthy", "dependencies": {"queue": "down"}, "error": str(exc)}, status_code=503)
    set_dependency_up(SERVICE, "queue", True)
    return JSONResponse({"service": SERVICE, "status": "ok", "dependencies": {"queue": "up"}})


@app.get("/results/{job_id}")
async def get_result(job_id: str, request: Request) -> JSONResponse:
    try:
        record = await app.state.redis.hgetall(job_key(job_id))
    except RedisError as exc:
        set_dependency_up(SERVICE, "queue", False)
        logger.error("queue_error", request_id=request.state.request_id, dependency="queue", operation="read", error=str(exc))
        return JSONResponse({"error": "queue_unavailable", "dependency": "queue"}, status_code=503)
    if not record:
        return JSONResponse({"error": "not_found", "status": "missing"}, status_code=404)
    data = {_text(k): _text(v) for k, v in record.items()}
    return JSONResponse({"id": job_id, **{k: data[k] for k in PUBLIC_FIELDS if k in data}})
