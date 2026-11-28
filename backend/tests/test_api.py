"""API tests against a fake microservice system (no Docker needed)."""

import httpx
import pytest
from fastapi.testclient import TestClient

from app.adapters.system_registry import SystemRegistry
from app.main import create_app
from app.schemas.system import SystemConfig

SYSTEM = SystemConfig.model_validate(
    {
        "system_id": "fake",
        "name": "Fake",
        "services": [
            {"id": "api", "health_url": "http://api.test/health", "dependencies": ["worker"]},
            {"id": "worker", "health_url": "http://worker.test/health", "dependencies": ["db"]},
            {"id": "db", "kind": "datastore"},
        ],
        "verification": {"endpoint": "http://api.test/check"},
    }
)


def make_client(handler) -> TestClient:  # type: ignore[no-untyped-def]
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    app = create_app(registry=SystemRegistry({"fake": SYSTEM}), http=http)
    return TestClient(app)


def healthy(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"status": "ok"})


def test_api_health() -> None:
    with make_client(healthy) as client:
        assert client.get("/api/health").json() == {"status": "ok"}


def test_list_and_get_systems() -> None:
    with make_client(healthy) as client:
        assert [s["system_id"] for s in client.get("/api/systems").json()] == ["fake"]
        assert client.get("/api/systems/fake").json()["name"] == "Fake"
        assert client.get("/api/systems/nope").status_code == 404


def test_status_all_healthy() -> None:
    with make_client(healthy) as client:
        body = client.get("/api/systems/fake/status").json()
    states = {s["service_id"]: s["state"] for s in body["services"]}
    assert states == {"api": "healthy", "worker": "healthy", "db": "unknown"}
    assert body["verification_ok"] is True


@pytest.mark.parametrize(
    ("worker_behaviour", "expected_state"),
    [("503", "unhealthy"), ("connect_error", "unreachable")],
)
def test_status_detects_failures(worker_behaviour: str, expected_state: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "worker.test":
            if worker_behaviour == "connect_error":
                raise httpx.ConnectError("refused", request=request)
            return httpx.Response(503, json={"status": "unhealthy"})
        if request.url.path == "/check":
            return httpx.Response(502)
        return httpx.Response(200)

    with make_client(handler) as client:
        body = client.get("/api/systems/fake/status").json()
    states = {s["service_id"]: s["state"] for s in body["services"]}
    assert states["worker"] == expected_state
    assert states["api"] == "healthy"
    assert body["verification_ok"] is False
    assert body["verification_status"] == 502


def test_slow_transaction_fails_verification() -> None:
    """A latency fault still answers 200: verification must not call it healthy."""
    import asyncio

    from app.tools.health import probe_system

    async def slow(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/check":
            await asyncio.sleep(0.05)
        return httpx.Response(200)

    async def run(max_latency_s: float | None):  # type: ignore[no-untyped-def]
        system = SYSTEM.model_copy(
            update={"verification": SYSTEM.verification.model_copy(update={"max_latency_s": max_latency_s})}
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as client:
            return await probe_system(client, system)

    slow_status = asyncio.run(run(0.01))
    assert slow_status.verification_status == 200 and slow_status.verification_ok is False
    assert slow_status.verification_latency_ms is not None and slow_status.verification_latency_ms >= 10
    assert asyncio.run(run(5.0)).verification_ok is True
    assert asyncio.run(run(None)).verification_ok is True


def test_metrics_history_reads_prometheus() -> None:
    """The chart endpoint queries the system's own prometheus_url and keeps only its services."""
    system = SYSTEM.model_copy(update={"prometheus_url": "http://prom.test:9090"})  # type: ignore[arg-type]
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "prom.test" and request.url.path == "/api/v1/query_range"
        query = request.url.params["query"]
        seen.append(query)
        values = [[100, "0.5"], [110, "NaN"]] if "histogram_quantile" not in query else [[100, "0.25"]]
        result = [
            {"metric": {"service": "api"}, "values": values},
            {"metric": {"service": "not-in-system"}, "values": [[100, "1"]]},
        ]
        return httpx.Response(200, json={"status": "success", "data": {"resultType": "matrix", "result": result}})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    app = create_app(registry=SystemRegistry({"fake": system}), http=http)
    with TestClient(app) as client:
        body = client.get("/api/systems/fake/metrics/history?minutes=5").json()
        assert client.get("/api/systems/nope/metrics/history").status_code == 404
    assert len(seen) == 2
    assert [s["service_id"] for s in body["services"]] == ["api"]
    assert body["services"][0]["points"] == [{"t": 100.0, "error_rate": 0.5, "p95_latency_s": 0.25}]


def test_metrics_history_errors() -> None:
    # no prometheus_url -> 404
    with make_client(healthy) as client:
        assert client.get("/api/systems/fake/metrics/history").status_code == 404

    # prometheus down -> 502
    system = SYSTEM.model_copy(update={"prometheus_url": "http://prom.test:9090"})  # type: ignore[arg-type]

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(down))
    app = create_app(registry=SystemRegistry({"fake": system}), http=http)
    with TestClient(app) as client:
        assert client.get("/api/systems/fake/metrics/history").status_code == 502
