"""The dashboard's live-update stream (SSE): read-only, announces changes, never changes anything."""

import asyncio

import httpx
from fastapi.testclient import TestClient

from app.adapters.system_registry import SystemRegistry
from app.api.events import change_events, change_signature
from app.database.incidents import IncidentRepository
from app.main import create_app
from app.schemas.system import SystemConfig

SYSTEM = SystemConfig.model_validate(
    {"system_id": "fake", "name": "Fake", "services": [{"id": "api", "health_url": "http://api.test/health"}], "verification": {"endpoint": "http://api.test/check"}}
)
NOW = "2026-01-01T00:00:00+00:00"


async def never_disconnected() -> bool:
    return False


def test_change_signature_follows_incidents_and_decisions(tmp_path) -> None:  # type: ignore[no-untyped-def]
    repo = IncidentRepository(tmp_path / "t.db")
    assert change_signature(repo) == {}
    inc = repo.create("fake", ["api"], ["api down"], NOW)
    first = change_signature(repo)
    assert list(first) == [inc.incident_id]
    repo.add_decision(inc.incident_id, "diagnosis", 1, "ok", {}, {}, NOW)
    assert change_signature(repo) != first
    repo.resolve(inc.incident_id, "2026-01-01T00:01:00+00:00")
    assert change_signature(repo)[inc.incident_id][0] == "resolved"


def test_stream_announces_new_incident_and_decision(tmp_path) -> None:  # type: ignore[no-untyped-def]
    repo = IncidentRepository(tmp_path / "t.db")

    async def run() -> list[str]:
        out: list[str] = []
        gen = change_events(repo, never_disconnected, poll_s=0.05, ping_s=0.1, max_seconds=2)
        out.append(await anext(gen))  # hello
        inc = repo.create("fake", ["api"], ["x"], NOW)
        out.append(await anext(gen))  # change: new incident
        repo.add_decision(inc.incident_id, "diagnosis", 1, "ok", {}, {}, NOW)
        nxt = await anext(gen)
        while nxt.startswith(": ping"):  # keep-alives may come first
            nxt = await anext(gen)
        out.append(nxt)  # change: the new decision
        out.append(await anext(gen))  # idle: a keep-alive comment, not a change
        await gen.aclose()
        return out

    out = asyncio.run(run())
    assert out[0].startswith("event: hello")
    assert 'event: change\ndata: {"incidents":["INC-001"]}' in out[1]
    assert any("change" in o and "INC-001" in o for o in out[2:])
    assert out[-1].startswith(": ping")


def test_stream_stops_when_the_client_disconnects(tmp_path) -> None:  # type: ignore[no-untyped-def]
    repo = IncidentRepository(tmp_path / "t.db")

    async def gone() -> bool:
        return True

    async def run() -> list[str]:
        return [e async for e in change_events(repo, gone, poll_s=0.01, max_seconds=5)]

    assert len(asyncio.run(run())) == 1  # only hello


def test_endpoint_serves_event_stream_and_is_read_only(tmp_path) -> None:  # type: ignore[no-untyped-def]
    repo = IncidentRepository(tmp_path / "t.db")
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    app = create_app(registry=SystemRegistry({"fake": SYSTEM}), http=http, incidents=repo)
    with TestClient(app) as client:
        with client.stream("GET", "/api/events/stream?max_seconds=0.3") as resp:
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("text/event-stream")
            assert resp.headers["cache-control"] == "no-cache"
            body = "".join(resp.iter_text())
        assert body.startswith('event: hello\ndata: {"incidents":0}')
        assert client.post("/api/events/stream").status_code == 405  # nothing can be written through it
