"""Read-only verification tests the Diagnosis Agent may run (an allow-list, nothing else).

Both tests are plain HTTP GETs against URLs taken from the system definition (health and logs of a service). They
change nothing. A test that cannot run returns ``ok=False``: that is "no evidence", never an exception.
"""

from __future__ import annotations

import time

import httpx

from app.schemas.analysis import Evidence, ProbeResult
from app.schemas.system import SystemConfig

ALLOWED_TESTS = ("health_probe", "error_logs_probe")
PROBE_LOG_LIMIT = 5


async def health_probe(http: httpx.AsyncClient, system: SystemConfig, service_id: str) -> tuple[ProbeResult, Evidence | None]:
    service = system.service(service_id)
    if service is None or service.health_url is None:
        return ProbeResult(test="health_probe", service=service_id, ok=False, finding="no health endpoint defined"), None
    started = time.perf_counter()
    try:
        resp = await http.get(str(service.health_url))
    except httpx.HTTPError as exc:
        finding = f"health endpoint unreachable ({type(exc).__name__})"
        evidence_ok = True  # unreachable IS a finding: the service does not answer
    else:
        ms = (time.perf_counter() - started) * 1000
        finding = f"health endpoint answered HTTP {resp.status_code} in {ms:.0f} ms"
        evidence_ok = True
    result = ProbeResult(test="health_probe", service=service_id, ok=evidence_ok, finding=finding, evidence_id=f"probe:{service_id}:health")
    evidence = Evidence(id=f"probe:{service_id}:health", kind="probe", service=service_id, summary=f"health probe of '{service_id}': {finding}", refers_to=[service_id])
    return result, evidence


async def error_logs_probe(http: httpx.AsyncClient, system: SystemConfig, service_id: str) -> tuple[ProbeResult, Evidence | None]:
    service = system.service(service_id)
    if service is None or service.logs_url is None:
        return ProbeResult(test="error_logs_probe", service=service_id, ok=False, finding="no log endpoint defined"), None
    try:
        resp = await http.get(str(service.logs_url), params={"limit": PROBE_LOG_LIMIT, "level": "ERROR"})
        resp.raise_for_status()
        records = resp.json()["records"]
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        return ProbeResult(test="error_logs_probe", service=service_id, ok=False, finding=f"logs could not be read ({type(exc).__name__})"), None
    newest = f"; newest: {records[-1].get('event')}" if records else ""
    finding = f"{len(records)} ERROR log record(s) in the latest {PROBE_LOG_LIMIT}{newest}"
    result = ProbeResult(test="error_logs_probe", service=service_id, ok=True, finding=finding, evidence_id=f"probe:{service_id}:error_logs")
    evidence = Evidence(id=f"probe:{service_id}:error_logs", kind="probe", service=service_id, summary=f"error-log probe of '{service_id}': {finding}", refers_to=[service_id])
    return result, evidence


PROBES = {"health_probe": health_probe, "error_logs_probe": error_logs_probe}
