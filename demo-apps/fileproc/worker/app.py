"""File worker: takes jobs off the Redis queue, "processes" the synthetic file and stores the result.

Same shape as every other component: ``/health``, ``/metrics``, ``/logs`` and ``/chaos``. Every job is also recorded with the HTTP metric
names (``method="JOB"``), so the platform's generic monitoring sees jobs the way it sees requests.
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
from common.queue import HEARTBEAT_KEY, HEARTBEAT_TTL_S, JOB_TTL_S, QUEUE_KEY, job_key, process_content

SERVICE = os.getenv("SERVICE_NAME", "worker")
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
WORK_DELAY_S = float(os.getenv("WORK_DELAY_S", "0.02"))
HEARTBEAT_INTERVAL_S = float(os.getenv("HEARTBEAT_INTERVAL_S", "1.0"))
JOB_ROUTE = "process_file"

MAX_RETRIES = int(os.getenv("MAX_RETRIES", "0"))  # a failed job goes back on the queue this many times (0 = never retried)

PROCESSED = Counter("files_processed_total", "Files handled by the worker.", ["service", "result"])
RETRIED = Counter("files_retried_total", "Failed jobs put back on the queue.", ["service"])
QUEUE_DEPTH = Gauge("fileproc_queue_depth", "Jobs waiting in the queue.", ["service"])
OLDEST_PENDING = Gauge("fileproc_oldest_pending_age_seconds", "Age of the oldest job still waiting in the queue (0 when it is empty).", ["service"])
LAST_SUCCESS = Gauge("fileproc_last_success_timestamp_seconds", "Unix time of the last successfully processed job.", ["service"])
HEARTBEAT_TS = Gauge("fileproc_worker_heartbeat_timestamp_seconds", "Unix time of the last heartbeat written to the queue store.", ["service"])

logger = JsonLogger(SERVICE)


def _text(value: object) -> str:
    return value.decode() if isinstance(value, bytes) else str(value)


async def process(r: redis.Redis, job_id: str, chaos: ChaosConfig) -> bool:
    """Handle one job; True when it succeeded. Raises RedisError on queue trouble."""
    started = time.perf_counter()
    key = job_key(job_id)
    record = {_text(k): _text(v) for k, v in (await r.hgetall(key)).items()}
    request_id = record.get("request_id", "")
    await r.hset(key, "status", "processing")
    await asyncio.sleep(WORK_DELAY_S + chaos.latency_ms / 1000)
    ok, error, extra = True, "", {}
    if chaos.error_rate and random.random() < chaos.error_rate:
        ok, error = False, "injected_fault"
        logger.error("injected_fault", request_id=request_id, job_id=job_id, path=JOB_ROUTE)
    else:
        extra = process_content(record.get("content", ""), record.get("operation", "checksum"))
    attempts = int(record.get("attempts", "0") or 0)
    if not ok and attempts < MAX_RETRIES:  # put it back (same job id: the result is written once, nothing runs twice successfully)
        await r.hset(key, mapping={"status": "queued", "attempts": str(attempts + 1)})
        await r.lpush(QUEUE_KEY, job_id)
        RETRIED.labels(SERVICE).inc()
        REQUESTS.labels(SERVICE, "JOB", JOB_ROUTE, "500").inc()
        LATENCY.labels(SERVICE, "JOB", JOB_ROUTE).observe(time.perf_counter() - started)
        logger.log("ERROR", "job_retry", request_id=request_id, job_id=job_id, path=JOB_ROUTE, status=500, attempt=attempts + 1)
        return False
    await r.hset(
        key,
        mapping={"status": "done" if ok else "failed", "processed_at": datetime.now(timezone.utc).isoformat(timespec="milliseconds"), **extra, **({"error": error} if error else {})},
    )
    await r.expire(key, JOB_TTL_S)
    elapsed = time.perf_counter() - started
    status = "200" if ok else "500"
    REQUESTS.labels(SERVICE, "JOB", JOB_ROUTE, status).inc()
    LATENCY.labels(SERVICE, "JOB", JOB_ROUTE).observe(elapsed)
    PROCESSED.labels(SERVICE, "done" if ok else "failed").inc()
    if ok:
        LAST_SUCCESS.labels(SERVICE).set(time.time())
    logger.log("INFO" if ok else "ERROR", "job_processed", request_id=request_id, job_id=job_id, path=JOB_ROUTE, status=int(status), duration_ms=round(elapsed * 1000, 1))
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
        except Exception as exc:  # noqa: BLE001 - one bad job must not stop the worker
            logger.error("unhandled_exception", path=JOB_ROUTE, error=repr(exc))
            await asyncio.sleep(0.2)


async def _oldest_pending_age(r: redis.Redis) -> float:
    """Seconds the job at the tail of the queue (the next one to be taken) has been waiting; 0 for an empty queue."""
    tail = await r.lindex(QUEUE_KEY, -1)
    if tail is None:
        return 0.0
    created = await r.hget(job_key(_text(tail)), "created_at")
    if created is None:
        return 0.0
    try:
        return max(0.0, (datetime.now(timezone.utc) - datetime.fromisoformat(_text(created))).total_seconds())
    except ValueError:
        return 0.0


async def heartbeat(app: FastAPI) -> None:
    """Tells the API (through Redis) that a worker is alive; the key expires if the worker stops."""
    r: redis.Redis = app.state.redis
    while True:
        try:
            await r.set(HEARTBEAT_KEY, datetime.now(timezone.utc).isoformat(timespec="seconds"), ex=HEARTBEAT_TTL_S)
            HEARTBEAT_TS.labels(SERVICE).set(time.time())
            QUEUE_DEPTH.labels(SERVICE).set(await r.llen(QUEUE_KEY))
            OLDEST_PENDING.labels(SERVICE).set(await _oldest_pending_age(r))
        except RedisError:
            pass  # the consumer loop reports queue outages
        await asyncio.sleep(HEARTBEAT_INTERVAL_S)


@asynccontextmanager
async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
    app.state.redis = redis.from_url(REDIS_URL, socket_connect_timeout=1.0, socket_timeout=5.0)
    app.state.tasks = [asyncio.create_task(consume(app), name="consumer"), asyncio.create_task(heartbeat(app), name="heartbeat")]
    logger.info("service_started", redis_url=REDIS_URL)
    yield
    for task in app.state.tasks:
        task.cancel()
    await asyncio.gather(*app.state.tasks, return_exceptions=True)
    await app.state.redis.aclose()


app = FastAPI(title="file-worker", lifespan=lifespan)
instrument(app, logger)


@app.get("/health")
async def health() -> JSONResponse:
    if app.state.tasks[0].done():
        logger.error("health_check_failed", error="consumer loop is not running")
        return JSONResponse({"service": SERVICE, "status": "unhealthy", "consumer": "stopped"}, status_code=503)
    try:
        await app.state.redis.ping()
    except RedisError as exc:
        set_dependency_up(SERVICE, "queue", False)
        logger.error("health_check_failed", dependency="queue", error=str(exc))
        return JSONResponse({"service": SERVICE, "status": "unhealthy", "consumer": "running", "dependencies": {"queue": "down"}, "error": str(exc)}, status_code=503)
    set_dependency_up(SERVICE, "queue", True)
    return JSONResponse({"service": SERVICE, "status": "ok", "consumer": "running", "dependencies": {"queue": "up"}})
