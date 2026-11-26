"""Health probing tools shared by the Monitoring and Verification agents."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone

import httpx

from app.schemas.system import ServiceConfig, ServiceHealth, SystemConfig, SystemStatus


async def probe_service(client: httpx.AsyncClient, service: ServiceConfig) -> ServiceHealth:
    if service.health_url is None:
        # Datastores are observed through their dependants (and, later, container state).
        return ServiceHealth(service_id=service.id, state="unknown", detail="no health endpoint configured")

    started = time.perf_counter()
    try:
        resp = await client.get(str(service.health_url))
    except httpx.HTTPError as exc:
        return ServiceHealth(service_id=service.id, state="unreachable", detail=type(exc).__name__)

    latency_ms = round((time.perf_counter() - started) * 1000, 1)
    state = "healthy" if resp.status_code == 200 else "unhealthy"
    detail = None if state == "healthy" else resp.text[:200]
    return ServiceHealth(
        service_id=service.id, state=state, http_status=resp.status_code, latency_ms=latency_ms, detail=detail
    )


async def run_verification(client: httpx.AsyncClient, system: SystemConfig) -> tuple[bool, int | None]:
    try:
        resp = await client.get(str(system.verification.endpoint))
    except httpx.HTTPError:
        return False, None
    return resp.status_code == system.verification.expected_status, resp.status_code


async def probe_system(client: httpx.AsyncClient, system: SystemConfig) -> SystemStatus:
    results = await asyncio.gather(*(probe_service(client, s) for s in system.services))
    ok, status = await run_verification(client, system)
    return SystemStatus(
        system_id=system.system_id,
        checked_at=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        services=list(results),
        verification_ok=ok,
        verification_status=status,
    )
