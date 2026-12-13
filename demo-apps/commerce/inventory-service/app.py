"""Inventory service: reserves stock in Redis."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

import redis.asyncio as redis
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from redis.exceptions import RedisError

from prometheus_client import Gauge

from common.observability import JsonLogger, instrument, set_dependency_up

SERVICE = os.getenv("SERVICE_NAME", "inventory")
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
DEMO_SKU = "demo-sku"
DEMO_STOCK = 1_000
RESEED_DEMO_STOCK = os.getenv("RESEED_DEMO_STOCK", "true").lower() == "true"
# The connection pool to Redis has a fixed upper bound; a request that finds it full waits POOL_WAIT_S for a connection and then fails.
POOL_MAX = int(os.getenv("REDIS_POOL_MAX", "10"))
POOL_WAIT_S = float(os.getenv("REDIS_POOL_WAIT_S", "1.5"))

logger = JsonLogger(SERVICE)

DB_POOL_IN_USE = Gauge("db_pool_in_use", "Connections of the datastore pool that are checked out right now.", ["service"])
DB_POOL_MAX = Gauge("db_pool_max", "Upper bound of the datastore connection pool.", ["service"])
DB_POOL_MAX.labels(SERVICE).set(POOL_MAX)


def pool_in_use(pool: object) -> int:
    return len(getattr(pool, "_in_use_connections", ()))


def stock_key(sku: str) -> str:
    return f"stock:{sku}"


@asynccontextmanager
async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
    app.state.pool = redis.BlockingConnectionPool.from_url(
        REDIS_URL, max_connections=POOL_MAX, timeout=POOL_WAIT_S, socket_connect_timeout=1.0, socket_timeout=1.0
    )
    app.state.redis = redis.Redis(connection_pool=app.state.pool)
    # /health pings Redis over its OWN small pool: a full business pool must not make a healthy Redis look dead.
    # A BLOCKING pool: when several probes arrive at once (Prometheus, the monitor, the simulator), a probe waits briefly for a
    # free connection instead of failing with "Too many connections", which would report a healthy service as unhealthy.
    app.state.health_pool = redis.BlockingConnectionPool.from_url(
        REDIS_URL, max_connections=4, timeout=1.0, socket_connect_timeout=1.0, socket_timeout=1.0
    )
    app.state.health_redis = redis.Redis(connection_pool=app.state.health_pool)
    app.state.leaked = []  # connections the leaking code path took and never gave back
    DB_POOL_IN_USE.labels(SERVICE).set_function(lambda: pool_in_use(app.state.pool))
    try:
        await app.state.redis.setnx(stock_key(DEMO_SKU), DEMO_STOCK)
        logger.info("service_started", redis_url=REDIS_URL)
    except RedisError as exc:
        logger.error("dependency_unreachable", dependency="redis", error=str(exc))
    yield
    await app.state.redis.aclose()
    await app.state.health_redis.aclose()


app = FastAPI(title="inventory-service", lifespan=lifespan)
instrument(app, logger)


class ReserveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")  # an unknown field is a client bug: answered with 422, not silently ignored

    sku: str = DEMO_SKU
    quantity: int = Field(1, ge=1, le=100)


@app.get("/health")
async def health() -> JSONResponse:
    try:
        await app.state.health_redis.ping()
    except RedisError as exc:
        set_dependency_up(SERVICE, "redis", False)
        logger.error("health_check_failed", dependency="redis", error=str(exc))
        return JSONResponse(
            {"service": SERVICE, "status": "unhealthy", "dependencies": {"redis": "down"}, "error": str(exc)},
            status_code=503,
        )
    set_dependency_up(SERVICE, "redis", True)
    in_use = pool_in_use(app.state.pool)
    if in_use >= POOL_MAX:  # Redis answers, but this service cannot get a connection to it: not ready
        logger.error("health_check_failed", dependency="redis_pool", error=f"connection pool exhausted ({in_use}/{POOL_MAX} in use)")
        return JSONResponse(
            {"service": SERVICE, "status": "unhealthy", "dependencies": {"redis": "up"}, "pool": {"in_use": in_use, "max": POOL_MAX}, "error": "connection pool exhausted"},
            status_code=503,
        )
    return JSONResponse({"service": SERVICE, "status": "ok", "dependencies": {"redis": "up"}, "pool": {"in_use": in_use, "max": POOL_MAX}})


async def _leak_connections(count: int) -> None:
    """The defective code path: it takes connections from the pool and never gives them back."""
    for _ in range(count):
        try:
            app.state.leaked.append(await app.state.pool.get_connection("GET"))
        except RedisError:
            return  # the pool is full already


@app.post("/reserve")
async def reserve(body: ReserveRequest, request: Request) -> JSONResponse:
    request_id = request.state.request_id
    r: redis.Redis = app.state.redis
    key = stock_key(body.sku)
    try:
        if app.state.chaos.leak_per_request:
            await _leak_connections(app.state.chaos.leak_per_request)
        if body.sku == DEMO_SKU and RESEED_DEMO_STOCK:
            # Redis runs without persistence; a restart wipes the stock. Reseed so a restart
            # really recovers the flow. (Set RESEED_DEMO_STOCK=false for the "state lost" scenario.)
            current = await r.get(key)
            if current is None or int(current) < 100:
                await r.set(key, DEMO_STOCK)
        remaining = await r.decrby(key, body.quantity)
        if remaining < 0:
            await r.incrby(key, body.quantity)
            logger.warning("out_of_stock", request_id=request_id, sku=body.sku)
            return JSONResponse({"error": "out_of_stock", "sku": body.sku}, status_code=409)
        if body.sku == DEMO_SKU and remaining < 100:
            # Keep the synthetic checkout runnable forever.
            await r.set(key, DEMO_STOCK)
            remaining = DEMO_STOCK
    except RedisError as exc:
        if "No connection available" in str(exc):  # the pool is full: Redis itself is fine, so it is NOT reported as a failed dependency
            in_use = pool_in_use(app.state.pool)
            logger.error("pool_exhausted", request_id=request_id, error=f"connection pool exhausted ({in_use}/{POOL_MAX} in use), waited {POOL_WAIT_S}s")
            return JSONResponse({"error": "pool_exhausted", "in_use": in_use, "max": POOL_MAX}, status_code=503)
        set_dependency_up(SERVICE, "redis", False)
        logger.error("redis_error", request_id=request_id, dependency="redis", operation="decrby", error=str(exc))
        return JSONResponse(
            {"error": "inventory_unavailable", "dependency": "redis", "detail": str(exc)},
            status_code=503,
        )
    logger.info("stock_reserved", request_id=request_id, sku=body.sku, quantity=body.quantity, remaining=remaining)
    return JSONResponse({"reserved": body.quantity, "sku": body.sku, "remaining": remaining})
