"""OpenTelemetry tracing for the demo services (optional, off unless an OTLP endpoint is configured).

With ``OTEL_EXPORTER_OTLP_ENDPOINT`` set (compose points it at Jaeger's OTLP/HTTP port) every incoming request, every
outgoing httpx call and every Redis command becomes a span; the W3C ``traceparent`` header carries the context from the
gateway to order to inventory, so one checkout is one trace. Without the variable, or if the libraries are missing or
the collector is down, nothing changes: tracing never makes a service fail.
"""

from __future__ import annotations

import os
from typing import Any

try:  # the API package is tiny; if it is missing tracing is simply off
    from opentelemetry import trace as _trace
except ImportError:  # pragma: no cover
    _trace = None  # type: ignore[assignment]

EXCLUDED_URLS = "health,metrics,logs,chaos,release,resources"  # infrastructure endpoints would drown the business traces


def current_trace_id() -> str | None:
    """Hex trace id of the active span, so log records can be matched to traces."""
    if _trace is None:
        return None
    context = _trace.get_current_span().get_span_context()
    return f"{context.trace_id:032x}" if context.is_valid else None


def setup_tracing(app: Any, service_name: str) -> bool:
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").rstrip("/")
    if not endpoint:
        return False
    try:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
        from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{endpoint}/v1/traces", timeout=2)))
        _trace.set_tracer_provider(provider)
        FastAPIInstrumentor.instrument_app(app, excluded_urls=EXCLUDED_URLS, exclude_spans=["receive", "send"])
        HTTPXClientInstrumentor().instrument()
        try:
            from opentelemetry.instrumentation.redis import RedisInstrumentor

            RedisInstrumentor().instrument()
        except Exception:  # noqa: BLE001 - services without Redis, or an older client
            pass
        return True
    except Exception:  # noqa: BLE001 - tracing must never take a service down
        return False
