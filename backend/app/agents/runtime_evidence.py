"""Generic, read-only evidence sources of the Diagnosis Agent about what CHANGED or RAN OUT, not only what failed.

* ``change_evidence``    - a release that became active shortly before a service first failed (and one that came AFTER the first failure);
* ``resource_evidence``  - a resource (pool, memory, ...) of a failing service that is saturated, measured from Prometheus;
* ``container_evidence`` - the executor's read-only container query: a container the kernel killed for exceeding its memory limit, one that is
                           not running, or one that does not exist at all (checked for the failing services and everything they depend on).

Nothing here names a service, a metric or a version: release endpoints, resource queries and thresholds come from ``systems/*.yaml``.
Every function only reads, and returns ``(evidence, notes)``; a source that cannot be read adds a note and no evidence (never a guess).
"""

from __future__ import annotations

from datetime import datetime, timezone

import httpx

from app.schemas.analysis import Evidence
from app.schemas.incident import IncidentRecord
from app.schemas.system import SystemConfig
from app.tools.executor_client import ExecutorClient, ExecutorUnavailable
from app.tools.prometheus import PrometheusClient, PrometheusError
from app.tools.release import ReleaseInfo, read_release


def _parse(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc) if value else None
    except ValueError:
        return None


def is_deploy_evidence(evidence_id: str) -> bool:
    """``change:<service>:deploy`` - a deploy that PRECEDED the first failure (the only change evidence that supports a cause)."""
    return evidence_id.startswith("change:") and evidence_id.endswith(":deploy")


def is_late_deploy_evidence(evidence_id: str) -> bool:
    """``change:<service>:deploy_after_onset`` - a release that came after the service had already failed."""
    return evidence_id.startswith("change:") and evidence_id.endswith(":deploy_after_onset")


def release_evidence_for(service: str, info: ReleaseInfo, first_seen: datetime, window_s: float) -> Evidence | None:
    """Evidence about the CURRENT release of one service, or None when it is not a deploy or not recent.

    Only an activation with reason ``deploy`` counts: the initial boot and a rollback are not new code.
    """
    current = next((p for p in reversed(info.history) if p.version == info.current and p.deactivated_at is None), None)
    if current is None or info.previous is None:
        return None
    reason = getattr(current, "reason", None)
    if reason is not None and reason != "deploy":
        return None
    lead = (first_seen - info.activated_at).total_seconds()
    if lead > window_s:
        return None  # activated long before the failure: no evidence of a link
    if lead >= 0:
        return Evidence(
            id=f"change:{service}:deploy", kind="change", service=service, refers_to=[service], observed_at=info.activated_at.isoformat(timespec="seconds"), value=lead,
            summary=f"release {info.current} (previous {info.previous}) became active {lead:.0f}s before '{service}' first failed",
        )
    return Evidence(
        id=f"change:{service}:deploy_after_onset", kind="change", service=service, refers_to=[service], observed_at=info.activated_at.isoformat(timespec="seconds"), value=lead,
        summary=f"release {info.current} became active {-lead:.0f}s AFTER '{service}' first failed: it cannot be the cause of the first failure",
    )


async def change_evidence(system: SystemConfig, http: httpx.AsyncClient, incident: IncidentRecord, notes: list[str]) -> list[Evidence]:
    window = system.analysis.recent_change_window_s
    detected = _parse(incident.detected_at) or datetime.now(timezone.utc)
    out: list[Evidence] = []
    for service_id in incident.affected_services:
        service = system.service(service_id)
        if service is None or service.release_url is None:
            continue
        info = await read_release(http, service)
        if info is None:
            notes.append(f"release information of '{service_id}' could not be read")
            continue
        first_seen = _parse(incident.service_first_seen.get(service_id)) or detected
        item = release_evidence_for(service_id, info, first_seen, window)
        if item is not None:
            out.append(item)
    return out


async def resource_evidence(system: SystemConfig, prom: PrometheusClient, incident: IncidentRecord, notes: list[str]) -> list[Evidence]:
    out: list[Evidence] = []
    affected = set(incident.affected_services)
    for res in system.analysis.resources:
        try:
            used = {labels.get("service"): v for labels, v in await prom.query(res.used)}
            limit = {labels.get("service"): v for labels, v in await prom.query(res.limit)}
        except PrometheusError as exc:
            notes.append(f"resource '{res.id}' could not be read ({exc})")
            continue
        for service, value in sorted(used.items(), key=lambda kv: str(kv[0])):
            if service not in affected or (res.services and service not in res.services) or not limit.get(service):
                continue
            ratio = value / limit[service]
            if ratio >= res.saturation:
                name = res.label or res.id
                out.append(Evidence(
                    id=f"metric:{service}:resource:{res.id}", kind="metric", service=str(service), refers_to=[str(service)], value=ratio,
                    summary=f"{name} of '{service}' is saturated: {value:g}/{limit[service]:g}{res.unit} in use ({ratio:.0%}, saturation limit {res.saturation:.0%})",
                ))
    return out


def with_dependencies(system: SystemConfig, services: list[str]) -> list[str]:
    """The failing services and everything they (transitively) depend on, in a stable order."""
    order: list[str] = []
    todo = list(services)
    while todo:
        sid = todo.pop(0)
        if sid in order:
            continue
        order.append(sid)
        svc = system.service(sid)
        if svc is not None:
            todo += [d for d in svc.dependencies if d not in order]
    return order


async def container_evidence(system: SystemConfig, executor: ExecutorClient | None, incident: IncidentRecord, notes: list[str]) -> list[Evidence]:
    if executor is None:
        return []
    out: list[Evidence] = []
    for service_id in with_dependencies(system, incident.affected_services):
        service = system.service(service_id)
        if service is None or not service.container:
            continue
        try:
            info = await executor.container_info(service.container)
        except ExecutorUnavailable:
            notes.append(f"container state of '{service_id}' could not be read from the executor")
            continue
        if info.oom_killed:
            out.append(Evidence(
                id=f"container:{service_id}:oom_killed", kind="container", service=service_id, refers_to=[service_id],
                summary=f"container of '{service_id}' was killed by the kernel for exceeding its memory limit (OOMKilled, exit code {info.exit_code if info.exit_code is not None else 'unknown'})",
            ))
        elif not info.exists:
            out.append(Evidence(
                id=f"container:{service_id}:missing", kind="container", service=service_id, refers_to=[service_id],
                summary=f"container '{service.container}' of '{service_id}' does not exist (it was never created or has been removed); a restart cannot bring it back",
            ))
        elif info.running is False:
            out.append(Evidence(
                id=f"container:{service_id}:not_running", kind="container", service=service_id, refers_to=[service_id],
                summary=f"container '{service.container}' of '{service_id}' exists but is not running (exit code {info.exit_code if info.exit_code is not None else 'unknown'})",
            ))
    return out
