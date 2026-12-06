"""Distributed traces from Jaeger (read-only) and their reduction to what the agents and the dashboard need.

Jaeger's query API returns raw traces; ``summarize_trace`` turns one into a flat list of spans with offsets, the services
it crossed, where the first error was raised and which span was slowest. Everything here is *observation*: a trace shows
which call failed first and how time was spent, it does not prove why. Callers must not present it as proof of cause.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any

import httpx
from pydantic import BaseModel, Field

from app.schemas.analysis import Evidence
from app.schemas.system import TracingConfig


class TraceError(RuntimeError):
    """Jaeger could not be queried (down, slow, unexpected answer)."""


class SpanView(BaseModel):
    span_id: str
    parent_id: str | None = None
    service: str
    operation: str
    start_ms: float = Field(description="Offset from the start of the trace.")
    duration_ms: float
    error: bool = False
    http_status: int | None = None
    peer: str | None = Field(None, description="What this call talks to, when known (db.system, peer.service, host).")


class TraceView(BaseModel):
    trace_id: str
    started_at: str
    duration_ms: float
    span_count: int
    services: list[str]
    error: bool
    error_service: str | None = None
    error_operation: str | None = None
    error_peer: str | None = None
    slowest_service: str | None = None
    slowest_operation: str | None = None
    slowest_ms: float | None = None
    jaeger_url: str | None = None
    spans: list[SpanView] = Field(default_factory=list)

    def path(self) -> str:
        return " > ".join(self.services)


def _tags(span: dict[str, Any]) -> dict[str, Any]:
    return {t.get("key"): t.get("value") for t in span.get("tags", []) if isinstance(t, dict)}


def _is_error(tags: dict[str, Any]) -> bool:
    if str(tags.get("error")).lower() == "true" or str(tags.get("otel.status_code")).upper() == "ERROR":
        return True
    status = _status(tags)
    return status is not None and status >= 500


def _status(tags: dict[str, Any]) -> int | None:
    for key in ("http.status_code", "http.response.status_code"):
        if key in tags:
            try:
                return int(tags[key])
            except (TypeError, ValueError):
                return None
    return None


def _peer(tags: dict[str, Any]) -> str | None:
    for key in ("peer.service", "db.system", "net.peer.name", "server.address"):
        if tags.get(key):
            return str(tags[key])
    return None


def summarize_trace(raw: dict[str, Any], ui_base: str | None = None) -> TraceView | None:
    """None for a trace without usable spans. Never raises on odd input."""
    try:
        spans_raw = [s for s in raw.get("spans", []) if isinstance(s, dict) and "startTime" in s]
        if not spans_raw:
            return None
        processes = raw.get("processes", {})
        origin = min(int(s["startTime"]) for s in spans_raw)
        end = max(int(s["startTime"]) + int(s.get("duration", 0)) for s in spans_raw)
        spans: list[SpanView] = []
        for s in sorted(spans_raw, key=lambda x: int(x["startTime"])):
            tags = _tags(s)
            parent = next((r["spanID"] for r in s.get("references", []) if r.get("refType") == "CHILD_OF"), None)
            spans.append(
                SpanView(
                    span_id=str(s["spanID"]),
                    parent_id=str(parent) if parent else None,
                    service=str(processes.get(s.get("processID"), {}).get("serviceName", "unknown")),
                    operation=str(s.get("operationName", "?")),
                    start_ms=round((int(s["startTime"]) - origin) / 1000, 2),
                    duration_ms=round(int(s.get("duration", 0)) / 1000, 2),
                    error=_is_error(tags),
                    http_status=_status(tags),
                    peer=_peer(tags),
                )
            )
        services = list(dict.fromkeys(sp.service for sp in spans))
        failing = [sp for sp in spans if sp.error]
        parents_of_errors = {sp.parent_id for sp in failing}
        # the origin of a failure is an error span none of whose children failed too: where it was first raised
        origins = [sp for sp in failing if sp.span_id not in parents_of_errors]
        first = min(origins, key=lambda sp: sp.start_ms) if origins else None
        slowest = max(spans, key=lambda sp: sp.duration_ms)
        trace_id = str(raw.get("traceID") or spans_raw[0].get("traceID"))
        return TraceView(
            trace_id=trace_id,
            started_at=datetime.fromtimestamp(origin / 1_000_000, timezone.utc).isoformat(timespec="milliseconds"),
            duration_ms=round((end - origin) / 1000, 2),
            span_count=len(spans),
            services=services,
            error=bool(failing),
            error_service=first.service if first else None,
            error_operation=first.operation if first else None,
            error_peer=first.peer if first else None,
            slowest_service=slowest.service,
            slowest_operation=slowest.operation,
            slowest_ms=slowest.duration_ms,
            jaeger_url=f"{ui_base.rstrip('/')}/trace/{trace_id}" if ui_base else None,
            spans=spans,
        )
    except (KeyError, TypeError, ValueError):
        return None


MAX_TRACE_EVIDENCE = 3


def trace_evidence(traces: list[TraceView], known_services: set[str]) -> list[Evidence]:
    """Up to three evidence items: the newest failing traces and the slowest one. Ids are ``trace:<16 hex>``."""
    failing = [t for t in traces if t.error][:2]
    slow = max((t for t in traces if t not in failing), key=lambda t: t.duration_ms, default=None)
    chosen = failing + ([slow] if slow is not None and not failing else [])
    out: list[Evidence] = []
    for t in chosen[:MAX_TRACE_EVIDENCE]:
        if t.error:
            peer = f" (calling {t.error_peer})" if t.error_peer else ""
            detail = f"first error raised in '{t.error_service}' by {t.error_operation}{peer}"
            origin = t.error_service or t.services[-1]
        else:
            detail = f"no error; slowest span {t.slowest_operation} in '{t.slowest_service}' took {t.slowest_ms} ms"
            origin = t.slowest_service or t.services[-1]
        refers = [s for s in dict.fromkeys([origin, t.error_peer or "", *t.services]) if s in known_services]
        out.append(
            Evidence(
                id=f"trace:{t.trace_id[:16]}",
                kind="trace",
                service=origin,
                summary=f"trace {t.trace_id[:8]} {t.path()} ({t.duration_ms:.0f} ms, {t.span_count} spans): {detail}"[:240],
                refers_to=refers if t.error else [origin],
                observed_at=t.started_at,
            )
        )
    return out


class JaegerClient:
    def __init__(self, http: httpx.AsyncClient, config: TracingConfig) -> None:
        self._http = http
        self._config = config

    @property
    def ui_url(self) -> str:
        return str(self._config.jaeger_ui_url or self._config.jaeger_url).rstrip("/")

    async def traces(
        self, service: str, *, lookback_s: float | None = None, start: datetime | None = None, end: datetime | None = None, limit: int | None = None
    ) -> list[TraceView]:
        """Newest-first traces that include ``service``. Raises :class:`TraceError`."""
        end_us = int((end.timestamp() if end else time.time()) * 1_000_000)
        start_us = int(start.timestamp() * 1_000_000) if start else end_us - int((lookback_s or self._config.lookback_s) * 1_000_000)
        params = {"service": service, "start": start_us, "end": end_us, "limit": limit or self._config.max_traces}
        try:
            resp = await self._http.get(f"{str(self._config.jaeger_url).rstrip('/')}/api/traces", params=params, timeout=5.0)
            resp.raise_for_status()
            data = resp.json()["data"]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            raise TraceError(f"traces could not be read from Jaeger ({type(exc).__name__})") from exc
        views = [v for raw in data if (v := summarize_trace(raw, self.ui_url)) is not None]
        return sorted(views, key=lambda v: v.started_at, reverse=True)
