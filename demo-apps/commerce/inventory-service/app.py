"""Inventory service: reserves stock in Redis."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

import redis.asyncio as redis
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from redis.exceptions import RedisError

from common.observability import JsonLogger, instrument, set_dependency_up

SERVICE = os.getenv("SERVICE_NAME", "inventory")
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379/0")
DEMO_SKU = "demo-sku"
DEMO_STOCK = 1_000
RESEED_DEMO_STOCK = os.getenv("RESEED_DEMO_STOCK", "true").lower() == "true"

logger = JsonLogger(SERVICE)


def stock_key(sku: str) -> str:
    return f"stock:{sku}"


@asynccontextmanager
async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
    app.state.redis = redis.from_url(REDIS_URL, socket_connect_timeout=1.0, socket_timeout=1.0)
    try:
        await app.state.redis.setnx(stock_key(DEMO_SKU), DEMO_STOCK)
        logger.info("service_started", redis_url=REDIS_URL)
    except RedisError as exc:
        logger.error("dependency_unreachable", dependency="redis", error=str(exc))
    yield
    await app.state.redis.aclose()


app = FastAPI(title="inventory-service", lifespan=lifespan)
instrument(app, logger)


class ReserveRequest(BaseModel):
    sku: str = DEMO_SKU
    quantity: int = Field(1, ge=1, le=100)


@app.get("/health")
async def health() -> JSONResponse:
    try:
        await app.state.redis.ping()
    except RedisError as exc:
        set_dependency_up(SERVICE, "redis", False)
        logger.error("health_check_failed", dependency="redis", error=str(exc))
        return JSONResponse(
            {"service": SERVICE, "status": "unhealthy", "dependencies": {"redis": "down"}, "error": str(exc)},
            status_code=503,
        )
    set_dependency_up(SERVICE, "redis", True)
    return JSONResponse({"service": SERVICE, "status": "ok", "dependencies": {"redis": "up"}})


@app.post("/reserve")
async def reserve(body: ReserveRequest, request: Request) -> JSONResponse:
    request_id = request.state.request_id
    r: redis.Redis = app.state.redis
    key = stock_key(body.sku)
    try:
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
        set_dependency_up(SERVICE, "redis", False)
        logger.error("redis_error", request_id=request_id, dependency="redis", operation="decrby", error=str(exc))
        return JSONResponse(
            {"error": "inventory_unavailable", "dependency": "redis", "detail": str(exc)},
            status_code=503,
        )
    logger.info("stock_reserved", request_id=request_id, sku=body.sku, quantity=body.quantity, remaining=remaining)
    return JSONResponse({"reserved": body.quantity, "sku": body.sku, "remaining": remaining})
