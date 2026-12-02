"""Read-only trace endpoints for the dashboard (Jaeger is queried, nothing is stored or changed)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.tools.traces import JaegerClient, TraceError, TraceView

router = APIRouter()
NOTE = "Traces show which calls failed or were slow and in what order. That timing is correlation, not proof of the cause."


class TraceList(BaseModel):
    system_id: str
    configured: bool
    available: bool = False
    error: str | None = None
    jaeger_ui_url: str | None = None
    entry_service: str | None = None
    note: str = NOTE
    traces: list[TraceView] = Field(default_factory=list)


class IncidentTraces(TraceList):
    incident_id: str = ""
    window_start: str | None = None
    window_end: str | None = None
    affected_services: list[str] = Field(default_factory=list)
    matching: list[str] = Field(default_factory=list, description="Trace ids that crossed at least one affected service.")


async def _fetch(request: Request, system_id: str, *, errors_only: bool, start: datetime | None, end: datetime | None, minutes: int | None) -> TraceList:
    system = request.app.state.registry.get(system_id)
    if system is None:
        raise HTTPException(status_code=404, detail=f"unknown system '{system_id}'")
    if system.tracing is None:
        return TraceList(system_id=system_id, configured=False)
    entry = system.tracing.entry_service or system.services[0].id
    client = JaegerClient(request.app.state.http, system.tracing)
    base = TraceList(system_id=system_id, configured=True, jaeger_ui_url=client.ui_url, entry_service=entry)
    try:
        traces = await client.traces(entry, lookback_s=minutes * 60 if minutes else None, start=start, end=end)
    except TraceError as exc:
        return base.model_copy(update={"error": str(exc)})
    if errors_only:
        traces = [t for t in traces if t.error]
    return base.model_copy(update={"available": True, "traces": traces})


@router.get("/systems/{system_id}/traces")
async def system_traces(system_id: str, request: Request, minutes: int = 15, errors_only: bool = False) -> TraceList:
    return await _fetch(request, system_id, errors_only=errors_only, start=None, end=None, minutes=max(1, min(minutes, 60)))


@router.get("/incidents/{incident_id}/traces")
async def incident_traces(incident_id: str, request: Request) -> IncidentTraces:
    """Traces around an incident: from a minute before it was detected until it was resolved (or now)."""
    incident = request.app.state.incidents.get(incident_id)
    if incident is None:
        raise HTTPException(status_code=404, detail=f"unknown incident '{incident_id}'")
    start = datetime.fromisoformat(incident.detected_at) - timedelta(seconds=60)
    end = datetime.fromisoformat(incident.resolved_at) if incident.resolved_at else datetime.now(timezone.utc)
    result = await _fetch(request, incident.system_id, errors_only=False, start=start, end=end, minutes=None)
    affected = set(incident.affected_services)
    return IncidentTraces(
        **result.model_dump(),
        incident_id=incident_id,
        window_start=start.isoformat(timespec="seconds"),
        window_end=end.isoformat(timespec="seconds"),
        affected_services=incident.affected_services,
        matching=[t.trace_id for t in result.traces if affected & set(t.services)],
    )
