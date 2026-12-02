"""Distributed traces: Jaeger JSON -> summaries -> evidence, the optional lookup in Diagnosis and the dashboard API."""

from __future__ import annotations

import time
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.adapters.system_registry import SystemRegistry
from app.agents.base import AgentRunError
from app.agents.diagnosis_agent import DiagnosisAgent
from app.database.incidents import IncidentRepository
from app.main import create_app
from app.schemas.incident import IncidentRecord
from app.schemas.system import SystemConfig
from app.tools.traces import JaegerClient, TraceError, summarize_trace, trace_evidence
from tests.test_analysis_agents import SYSTEM as BASE
from tests.test_analysis_agents import ScriptedLLM, World

pytestmark = pytest.mark.anyio

_DATA = BASE.model_dump(mode="json")
TRACED = SystemConfig.model_validate(
    {**_DATA, "tracing": {"jaeger_url": "http://jaeger.test", "entry_service": "api"}, "analysis": {**_DATA["analysis"], "hypothesis_testing": True}}
)
NOW_US = int(time.time() * 1_000_000)


def span(sid: str, process: str, op: str, start: int, dur: int, parent: str | None = None, **tags: Any) -> dict[str, Any]:
    return {
        "traceID": "abcdef0123456789abcdef0123456789",
        "spanID": sid,
        "operationName": op,
        "startTime": NOW_US + start,
        "duration": dur,
        "processID": process,
        "references": [{"refType": "CHILD_OF", "spanID": parent}] if parent else [],
        "tags": [{"key": k.replace("_", "."), "value": v} for k, v in tags.items()],
    }


def failing_trace(trace_id: str = "abcdef0123456789abcdef0123456789") -> dict[str, Any]:
    """api -> worker -> db; the call to db fails first, everything above it fails because of it."""
    spans = [
        span("a1", "p1", "GET /check", 0, 52_000, http_status_code=502, error=True),
        span("w1", "p2", "POST /work", 2_000, 48_000, "a1", http_status_code=500, error=True),
        span("d1", "p2", "CONNECT db", 5_000, 40_000, "w1", peer_service="db", error=True),
    ]
    for s in spans:
        s["traceID"] = trace_id
    return {"traceID": trace_id, "spans": spans, "processes": {"p1": {"serviceName": "api"}, "p2": {"serviceName": "worker"}}}


def healthy_trace() -> dict[str, Any]:
    spans = [span("a9", "p1", "GET /check", 0, 8_000, http_status_code=200), span("w9", "p2", "POST /work", 1_000, 6_000, "a9", http_status_code=200)]
    for s in spans:
        s["traceID"] = "99" * 16
    return {"traceID": "99" * 16, "spans": spans, "processes": {"p1": {"serviceName": "api"}, "p2": {"serviceName": "worker"}}}


# --- summaries ------------------------------------------------------------------------------


def test_summary_finds_the_path_timing_and_first_error() -> None:
    view = summarize_trace(failing_trace(), "http://localhost:16686/")
    assert view.services == ["api", "worker"] and view.span_count == 3 and view.error
    assert view.duration_ms == 52.0
    assert (view.error_service, view.error_operation, view.error_peer) == ("worker", "CONNECT db", "db")  # raised deepest, first
    assert (view.slowest_service, view.slowest_ms) == ("api", 52.0)
    assert view.jaeger_url == "http://localhost:16686/trace/abcdef0123456789abcdef0123456789"
    assert [s.start_ms for s in view.spans] == [0.0, 2.0, 5.0]  # offsets for the timeline
    assert view.spans[1].parent_id == "a1"


def test_a_healthy_trace_has_no_error_origin() -> None:
    view = summarize_trace(healthy_trace())
    assert not view.error and view.error_service is None and view.jaeger_url is None


@pytest.mark.parametrize("raw", [{}, {"spans": []}, {"spans": [{"spanID": "x"}]}, {"spans": [{"startTime": "nope", "spanID": "x"}]}])
def test_malformed_traces_are_skipped_not_raised(raw: dict[str, Any]) -> None:
    assert summarize_trace(raw) is None


def test_evidence_ids_and_references_stay_inside_the_system() -> None:
    views = [summarize_trace(failing_trace(f"{i:02x}" * 16)) for i in range(5)] + [summarize_trace(healthy_trace())]
    items = trace_evidence(views, {"api", "worker", "db"})
    assert 1 <= len(items) <= 3 and all(e.kind == "trace" and e.id.startswith("trace:") and len(e.id) == 22 for e in items)
    assert set(items[0].refers_to) == {"worker", "db", "api"}  # the dependency named by the failing call is included
    assert "first error raised in 'worker'" in items[0].summary
    quiet = trace_evidence([summarize_trace(healthy_trace())], {"api", "worker", "db"})
    assert len(quiet) == 1 and "no error" in quiet[0].summary


# --- Jaeger client --------------------------------------------------------------------------


async def test_client_queries_jaeger_and_sorts_newest_first() -> None:
    seen: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(request.url.params)
        older = healthy_trace()
        return httpx.Response(200, json={"data": [older, failing_trace()]})

    client = JaegerClient(httpx.AsyncClient(transport=httpx.MockTransport(handler)), TRACED.tracing)
    traces = await client.traces("api")
    assert seen["service"] == "api" and int(seen["end"]) > int(seen["start"]) and seen["limit"] == "20"
    assert [t.trace_id[:2] for t in traces] and len(traces) == 2


@pytest.mark.parametrize("response", [httpx.Response(500), httpx.Response(200, text="not json"), httpx.Response(200, json={"no": "data"})])
async def test_client_failures_raise_trace_error(response: httpx.Response) -> None:
    client = JaegerClient(httpx.AsyncClient(transport=httpx.MockTransport(lambda r: response)), TRACED.tracing)
    with pytest.raises(TraceError):
        await client.traces("api")


# --- Diagnosis ------------------------------------------------------------------------------


class TracedWorld(World):
    def __init__(self, jaeger: Any = None) -> None:
        super().__init__()
        self.jaeger = jaeger if jaeger is not None else (lambda: httpx.Response(200, json={"data": [failing_trace()]}))

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "jaeger.test":
            result = self.jaeger()
            if isinstance(result, Exception):
                raise result
            return result
        if request.url.path == "/health":
            return httpx.Response(200)
        return super().handler(request)


def record() -> IncidentRecord:
    return IncidentRecord(incident_id="INC-001", system_id="fake", affected_services=["api", "worker"], symptoms=["x"], detected_at="t", updated_at="t")


async def diagnose(world: TracedWorld, llm: ScriptedLLM | None = None):  # type: ignore[no-untyped-def]
    http = httpx.AsyncClient(transport=httpx.MockTransport(world.handler))
    return await DiagnosisAgent(TRACED, http, llm or ScriptedLLM()).run(record())


async def test_diagnosis_collects_traces_as_evidence_with_ids() -> None:
    run = await diagnose(TracedWorld())
    traces = [e for e in run.evidence if e.kind == "trace"]
    assert len(traces) == 1 and traces[0].id == "trace:abcdef0123456789"
    assert "db" in traces[0].refers_to
    assert any("not proof of cause" in u for u in run.result.uncertainties)  # honest about what traces mean


async def test_a_model_can_cite_a_trace_and_an_invented_trace_is_rejected() -> None:
    cite = '{"candidates":[{"service":"db","reason":"r","evidence_ids":["trace:abcdef0123456789"],"confidence":0.8}]}'
    run = await diagnose(TracedWorld(), ScriptedLLM(diagnosis=[cite]))
    assert "trace:abcdef0123456789" in [i for c in run.result.candidates for i in c.evidence_ids]
    invented = cite.replace("abcdef0123456789", "ffffffffffffffff")
    with pytest.raises(AgentRunError, match="not collected"):
        await diagnose(TracedWorld(), ScriptedLLM(diagnosis=[invented]))


@pytest.mark.parametrize(
    "jaeger",
    [lambda: httpx.Response(503), lambda: httpx.ConnectError("down"), lambda: httpx.Response(200, json={"data": []})],
    ids=["http-error", "unreachable", "no-traces"],
)
async def test_without_traces_the_analysis_continues_on_logs_and_metrics(jaeger: Any) -> None:
    run = await diagnose(TracedWorld(jaeger))
    assert not [e for e in run.evidence if e.kind == "trace"]
    assert run.result.candidates and [e for e in run.evidence if e.kind == "log"]
    assert any("No distributed traces" in u for u in run.result.uncertainties)


async def test_trace_evidence_supports_the_service_where_the_error_started() -> None:
    run = await diagnose(TracedWorld())
    scored = {h.service: h for h in run.hypothesis.hypotheses}
    assert "trace:abcdef0123456789" in scored["worker"].supporting and "trace:abcdef0123456789" in scored["db"].supporting


# --- API ------------------------------------------------------------------------------------


def make_client(tmp_path, system: SystemConfig, jaeger: Any):  # type: ignore[no-untyped-def]
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "jaeger.test":
            result = jaeger()
            if isinstance(result, Exception):
                raise result
            return result
        return httpx.Response(200)

    repo = IncidentRepository(tmp_path / "t.db")
    app = create_app(registry=SystemRegistry({system.system_id: system}), http=httpx.AsyncClient(transport=httpx.MockTransport(handler)), incidents=repo)
    return TestClient(app), repo


def test_api_lists_traces_and_flags_failing_ones(tmp_path) -> None:  # type: ignore[no-untyped-def]
    client, _ = make_client(tmp_path, TRACED, lambda: httpx.Response(200, json={"data": [healthy_trace(), failing_trace()]}))
    with client:
        body = client.get("/api/systems/fake/traces").json()
        assert body["configured"] and body["available"] and body["jaeger_ui_url"] == "http://jaeger.test"
        assert {t["error"] for t in body["traces"]} == {True, False} and "correlation" in body["note"]
        only = client.get("/api/systems/fake/traces?errors_only=true").json()["traces"]
        assert len(only) == 1 and only[0]["error_service"] == "worker" and only[0]["spans"]
        assert client.get("/api/systems/nope/traces").status_code == 404


def test_api_is_honest_when_tracing_is_missing_or_down(tmp_path) -> None:  # type: ignore[no-untyped-def]
    client, _ = make_client(tmp_path, BASE, lambda: httpx.Response(200))
    with client:
        assert client.get("/api/systems/fake/traces").json()["configured"] is False
    client, _ = make_client(tmp_path, TRACED, lambda: httpx.ConnectError("down"))
    with client:
        body = client.get("/api/systems/fake/traces").json()
        assert body["configured"] and not body["available"] and body["traces"] == [] and "could not be read" in body["error"]


def test_incident_traces_are_matched_to_the_affected_services(tmp_path) -> None:  # type: ignore[no-untyped-def]
    client, repo = make_client(tmp_path, TRACED, lambda: httpx.Response(200, json={"data": [failing_trace()]}))
    incident = repo.create("fake", ["worker"], ["x"], "2020-01-01T00:00:00.000+00:00")
    with client:
        body = client.get(f"/api/incidents/{incident.incident_id}/traces").json()
        assert body["incident_id"] == incident.incident_id and body["matching"] == ["abcdef0123456789abcdef0123456789"]
        assert body["window_start"].startswith("2019-12-31T23:59")
        assert client.get("/api/incidents/INC-999/traces").status_code == 404
    other = repo.create("fake", ["db"], ["x"], "2020-01-01T00:00:00.000+00:00")
    with client:
        assert client.get(f"/api/incidents/{other.incident_id}/traces").json()["matching"] == []


def test_entry_service_must_exist() -> None:
    with pytest.raises(ValueError, match="entry_service"):
        SystemConfig.model_validate({**_DATA, "tracing": {"jaeger_url": "http://j.test", "entry_service": "ghost"}})
