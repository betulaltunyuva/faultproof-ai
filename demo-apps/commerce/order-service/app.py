"""Order service: creates orders after reserving stock in the inventory service."""

from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from common.http import call, make_client
from common.observability import JsonLogger, instrument, memory_limit_bytes, memory_usage_bytes, set_dependency_up

SERVICE = os.getenv("SERVICE_NAME", "order")
INVENTORY_URL = os.getenv("INVENTORY_URL", "http://localhost:8102").rstrip("/")

# Release 1.5.0 is the "bad deploy": a real code defect in how this service calls inventory (see _inventory_payload).
BAD_RELEASE = os.getenv("BAD_RELEASE_VERSION", "1.5.0")
# A leaking code path: when /chaos sets leak_per_request, every order keeps that many KB in memory for ever. Memory use also slows the service down
# (garbage-collection / swapping pressure) from LEAK_SLOWDOWN_FROM of the container limit upwards, up to LEAK_MAX_DELAY_MS.
LEAK_SLOWDOWN_FROM = float(os.getenv("LEAK_SLOWDOWN_FROM", "0.4"))
LEAK_MAX_DELAY_MS = int(os.getenv("LEAK_MAX_DELAY_MS", "1500"))

logger = JsonLogger(SERVICE)


@asynccontextmanager
async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
    app.state.http = make_client()
    app.state.leaked = []  # what the leaking code path keeps (only ever filled while /chaos has leak_per_request > 0)
    logger.info("service_started", inventory_url=INVENTORY_URL, release=app.state.release.current)
    yield
    await app.state.http.aclose()


app = FastAPI(title="order-service", lifespan=lifespan)
instrument(app, logger)


class OrderRequest(BaseModel):
    sku: str = "demo-sku"
    quantity: int = Field(1, ge=1, le=100)


def _inventory_payload(body: OrderRequest, release: str) -> dict[str, object]:
    """The request body sent to inventory. Release 1.5.0 renamed the field in this service only (inventory still expects ``quantity``)."""
    if release == BAD_RELEASE:
        return {"sku": body.sku, "qty": body.quantity}
    return body.model_dump()


async def _leak_and_slow(request_id: str) -> None:
    per_request = app.state.chaos.leak_per_request
    if per_request:
        app.state.leaked.append(b"x" * (per_request * 1024))  # a repeated byte is really written: the pages count as used memory
    limit, used = memory_limit_bytes(), memory_usage_bytes()
    if limit == limit and used == used and limit > 0:  # (NaN means "unknown")
        pressure = (used / limit - LEAK_SLOWDOWN_FROM) / (1 - LEAK_SLOWDOWN_FROM)
        if pressure > 0 and app.state.leaked:
            await asyncio.sleep(min(1.0, pressure) * LEAK_MAX_DELAY_MS / 1000)


@app.get("/health")
async def health(request: Request) -> JSONResponse:
    # Shallow check: is the inventory service reachable at all? Whether it is *healthy*
    # is its own health endpoint's job; this keeps health checks from cascading.
    try:
        await call(app.state.http, "GET", f"{INVENTORY_URL}/health", request.state.request_id)
    except httpx.HTTPError as exc:
        set_dependency_up(SERVICE, "inventory", False)
        logger.error("health_check_failed", dependency="inventory", error=repr(exc))
        return JSONResponse(
            {"service": SERVICE, "status": "unhealthy", "dependencies": {"inventory": "unreachable"}},
            status_code=503,
        )
    set_dependency_up(SERVICE, "inventory", True)
    return JSONResponse({"service": SERVICE, "status": "ok", "dependencies": {"inventory": "reachable"}})


@app.post("/orders")
async def create_order(body: OrderRequest, request: Request) -> JSONResponse:
    request_id = request.state.request_id
    await _leak_and_slow(request_id)
    try:
        resp = await call(
            app.state.http, "POST", f"{INVENTORY_URL}/reserve", request_id, json=_inventory_payload(body, app.state.release.current)
        )
    except httpx.HTTPError as exc:
        logger.error("dependency_unreachable", request_id=request_id, dependency="inventory", error=repr(exc))
        return JSONResponse({"error": "order_failed", "upstream": "inventory", "detail": "unreachable"}, status_code=503)

    if resp.status_code == 409:
        return JSONResponse({"error": "out_of_stock", "sku": body.sku}, status_code=409)
    if 400 <= resp.status_code < 500:
        # inventory refused the request itself: this service sent something it does not accept, a defect on OUR side, not an upstream outage
        logger.error(
            "bad_upstream_request",
            request_id=request_id,
            dependency="inventory",
            upstream_status=resp.status_code,
            release=app.state.release.current,
            upstream_body=resp.text[:300],
        )
        return JSONResponse({"error": "internal_error", "detail": "request rejected by inventory"}, status_code=500)
    if resp.status_code >= 400:
        logger.error(
            "upstream_error",
            request_id=request_id,
            dependency="inventory",
            upstream_status=resp.status_code,
            upstream_body=resp.text[:300],
        )
        return JSONResponse(
            {"error": "order_failed", "upstream": "inventory", "upstream_status": resp.status_code},
            status_code=502,
        )

    order_id = f"ORD-{uuid.uuid4().hex[:8].upper()}"
    logger.info("order_created", request_id=request_id, order_id=order_id, sku=body.sku, quantity=body.quantity)
    return JSONResponse({"order_id": order_id, "sku": body.sku, "quantity": body.quantity}, status_code=201)
