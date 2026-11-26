"""Order service: creates orders after reserving stock in the inventory service."""

from __future__ import annotations

import os
import uuid
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from common.http import call, make_client
from common.observability import JsonLogger, instrument, set_dependency_up

SERVICE = os.getenv("SERVICE_NAME", "order")
INVENTORY_URL = os.getenv("INVENTORY_URL", "http://localhost:8102").rstrip("/")

logger = JsonLogger(SERVICE)


@asynccontextmanager
async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
    app.state.http = make_client()
    logger.info("service_started", inventory_url=INVENTORY_URL)
    yield
    await app.state.http.aclose()


app = FastAPI(title="order-service", lifespan=lifespan)
instrument(app, logger)


class OrderRequest(BaseModel):
    sku: str = "demo-sku"
    quantity: int = Field(1, ge=1, le=100)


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
    try:
        resp = await call(
            app.state.http, "POST", f"{INVENTORY_URL}/reserve", request_id, json=body.model_dump()
        )
    except httpx.HTTPError as exc:
        logger.error("dependency_unreachable", request_id=request_id, dependency="inventory", error=repr(exc))
        return JSONResponse({"error": "order_failed", "upstream": "inventory", "detail": "unreachable"}, status_code=503)

    if resp.status_code == 409:
        return JSONResponse({"error": "out_of_stock", "sku": body.sku}, status_code=409)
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
