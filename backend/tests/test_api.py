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
