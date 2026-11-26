"""Small HTTP helper for service-to-service calls with request-id propagation."""

from __future__ import annotations

import os
from typing import Any

import httpx

UPSTREAM_TIMEOUT_S = float(os.getenv("UPSTREAM_TIMEOUT_S", "3.0"))


def make_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(UPSTREAM_TIMEOUT_S, connect=1.0))


async def call(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    request_id: str,
    json: Any | None = None,
) -> httpx.Response:
    return await client.request(method, url, json=json, headers={"x-request-id": request_id})
