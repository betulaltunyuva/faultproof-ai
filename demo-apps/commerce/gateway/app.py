"""API gateway: public entry point. ``/checkout-test`` is the end-to-end probe used for verification."""

from __future__ import annotations

import os
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from common.http import call, make_client
from common.observability import JsonLogger, instrument, set_dependency_up

SERVICE = os.getenv("SERVICE_NAME", "gateway")
ORDER_URL = os.getenv("ORDER_URL", "http://localhost:8101").rstrip("/")

logger = JsonLogger(SERVICE)


@asynccontextmanager
async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
    app.state.http = make_client()
    logger.info("service_started", order_url=ORDER_URL)
    yield
    await app.state.http.aclose()


app = FastAPI(title="gateway", lifespan=lifespan)
instrument(app, logger)


class CheckoutRequest(BaseModel):
    sku: str = "demo-sku"
    quantity: int = Field(1, ge=1, le=100)


async def _checkout(body: CheckoutRequest, request_id: str) -> JSONResponse:
    try:
        resp = await call(app.state.http, "POST", f"{ORDER_URL}/orders", request_id, json=body.model_dump())
    except httpx.HTTPError as exc:
        logger.error("dependency_unreachable", request_id=request_id, dependency="order", error=repr(exc))
        return JSONResponse({"ok": False, "error": "checkout_failed", "upstream": "order", "detail": "unreachable"}, status_code=503)

    if resp.status_code == 201:
        return JSONResponse({"ok": True, "request_id": request_id, **resp.json()}, status_code=200)

    logger.error(
        "upstream_error",
        request_id=request_id,
        dependency="order",
        upstream_status=resp.status_code,
        upstream_body=resp.text[:300],
    )
    status = 409 if resp.status_code == 409 else 502
    return JSONResponse(
        {"ok": False, "error": "checkout_failed", "upstream": "order", "upstream_status": resp.status_code},
        status_code=status,
    )


@app.get("/health")
async def health(request: Request) -> JSONResponse:
    try:
        await call(app.state.http, "GET", f"{ORDER_URL}/health", request.state.request_id)
    except httpx.HTTPError as exc:
        set_dependency_up(SERVICE, "order", False)
        logger.error("health_check_failed", dependency="order", error=repr(exc))
        return JSONResponse(
            {"service": SERVICE, "status": "unhealthy", "dependencies": {"order": "unreachable"}},
            status_code=503,
        )
    set_dependency_up(SERVICE, "order", True)
    return JSONResponse({"service": SERVICE, "status": "ok", "dependencies": {"order": "reachable"}})


@app.post("/checkout")
async def checkout(body: CheckoutRequest, request: Request) -> JSONResponse:
    return await _checkout(body, request.state.request_id)


@app.get("/checkout-test")
async def checkout_test(request: Request) -> JSONResponse:
    """Synthetic transaction through gateway → order → inventory → redis."""
    return await _checkout(CheckoutRequest(), request.state.request_id)
