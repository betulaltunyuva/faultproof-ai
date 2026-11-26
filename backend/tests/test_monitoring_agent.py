"""Monitoring Agent detection logic with mocked Prometheus and health responses (no Docker)."""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from app.adapters.system_registry import SystemRegistry
from app.agents.monitoring_agent import MetricsSnapshot, MonitoringAgent, evaluate
from app.database.incidents import IncidentRepository
from app.main import create_app
from app.schemas.system import SystemConfig, SystemStatus

SYSTEM = SystemConfig.model_validate(
    {
        "system_id": "fake",
        "name": "Fake",
        "prometheus_url": "http://prom.test",
        "monitoring": {
            "interval_s": 1,
            "window": "30s",
            "error_rate_threshold": 0.2,
            "p95_latency_s": 1.0,
            "min_requests": 5,
            "confirm_checks": 2,
            "resolve_checks": 2,
        },
        "services": [
            {"id": "api", "health_url": "http://api.test/health", "dependencies": ["worker"]},
            {"id": "worker", "health_url": "http://worker.test/health", "dependencies": ["db"]},
            {"id": "db", "kind": "datastore"},
        ],
        "verification": {"endpoint": "http://api.test/check"},
    }
)
CONFIG = SYSTEM.monitoring
assert CONFIG is not None


class FakeWorld:
    """Mutable fake system: what Prometheus reports and how health endpoints answer."""

    def __init__(self) -> None:
        self.health = {"api": 200, "worker": 200}
        self.verification = 200
        self.requests = {"api": 100.0, "worker": 100.0}
        self.errors = {"api": 0.0, "worker": 0.0}
        self.p95 = {"api": 0.05, "worker": 0.05}
        self.deps_down: list[tuple[str, str]] = []
        self.prometheus_up = True

    def break_worker(self) -> None:
        self.health["worker"] = 503
        self.health["api"] = 503
        self.verification = 502
        self.errors = {"api": 90.0, "worker": 100.0}
        self.deps_down = [("worker", "db")]

    def heal(self) -> None:
        self.__init__()  # type: ignore[misc]

    def handler(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if host == "prom.test":
            if not self.prometheus_up:
                return httpx.Response(503)
            return self._prometheus(request.url.params["query"])
        if request.url.path == "/check":
            return httpx.Response(self.verification)
        return httpx.Response(self.health[host.split(".")[0]])

    def _prometheus(self, query: str) -> httpx.Response:
        def vector(items: list[tuple[dict[str, str], float]]) -> httpx.Response:
            result = [{"metric": m, "value": [0, str(v)]} for m, v in items]
            return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": result}})

        if "histogram_quantile" in query:
            return vector([({"service": s}, v) for s, v in self.p95.items()])
        if "dependency_up" in query:
            return vector([({"service": s, "dependency": d}, 0.0) for s, d in self.deps_down])
        if "status=~" in query:
            return vector([({"service": s}, v) for s, v in self.errors.items()])
        return vector([({"service": s}, v) for s, v in self.requests.items()])


@pytest.fixture
def world() -> FakeWorld:
    return FakeWorld()


@pytest.fixture
def repo(tmp_path) -> IncidentRepository:  # type: ignore[no-untyped-def]
    return IncidentRepository(tmp_path / "test.db")


def make_agent(world: FakeWorld, repo: IncidentRepository) -> MonitoringAgent:
    http = httpx.AsyncClient(transport=httpx.MockTransport(world.handler))
    return MonitoringAgent(SYSTEM, http, repo)


def status(**states: str) -> SystemStatus:
    return SystemStatus(
        system_id="fake",
        checked_at="now",
        services=[{"service_id": k, "state": v} for k, v in states.items()],
        verification_ok=True,
    )


# --- evaluate(): pure threshold logic -------------------------------------------------------


def test_evaluate_healthy_has_no_findings() -> None:
    metrics = MetricsSnapshot(requests={"api": 100}, errors_5xx={"api": 1}, p95_latency_s={"api": 0.1})
    assert evaluate(SYSTEM, CONFIG, status(api="healthy"), metrics) == {}


def test_evaluate_error_rate_threshold_comes_from_config() -> None:
    metrics = MetricsSnapshot(requests={"api": 100}, errors_5xx={"api": 30})
    assert "api" in evaluate(SYSTEM, CONFIG, status(api="healthy"), metrics)
    relaxed = CONFIG.model_copy(update={"error_rate_threshold": 0.5})
    assert evaluate(SYSTEM, relaxed, status(api="healthy"), metrics) == {}


def test_evaluate_ignores_rates_with_too_few_requests() -> None:
    metrics = MetricsSnapshot(requests={"api": 2}, errors_5xx={"api": 2}, p95_latency_s={"api": 9.0})
    assert evaluate(SYSTEM, CONFIG, status(api="healthy"), metrics) == {}


def test_evaluate_latency_and_dependency_and_health() -> None:
    metrics = MetricsSnapshot(
        requests={"api": 50}, p95_latency_s={"api": 2.5}, dependencies_down=[("worker", "db")]
    )
    findings = evaluate(SYSTEM, CONFIG, status(api="healthy", worker="unreachable", db="unknown"), metrics)
    assert list(findings) == ["api", "worker"]  # order follows the system definition
    assert "p95 latency" in findings["api"][0]
    assert any("health check failed" in s for s in findings["worker"])
    assert any("dependency 'db'" in s for s in findings["worker"])


def test_evaluate_works_without_metrics() -> None:
    findings = evaluate(SYSTEM, CONFIG, status(api="unhealthy"), None)
    assert list(findings) == ["api"]


# --- check_once(): incident lifecycle -------------------------------------------------------


@pytest.mark.anyio
async def test_healthy_system_opens_no_incident(world, repo) -> None:  # type: ignore[no-untyped-def]
    agent = make_agent(world, repo)
    for _ in range(5):
        assert (await agent.check_once()).action == "none"
    assert repo.list() == []


@pytest.mark.anyio
async def test_single_blip_does_not_open_incident(world, repo) -> None:  # type: ignore[no-untyped-def]
    agent = make_agent(world, repo)
    world.break_worker()
    assert (await agent.check_once()).action == "pending"
    world.heal()
    assert (await agent.check_once()).action == "none"
    world.break_worker()
    assert (await agent.check_once()).action == "pending"  # streak restarted, still not confirmed
    assert repo.list() == []


@pytest.mark.anyio
async def test_sustained_failure_opens_one_incident_then_updates_it(world, repo) -> None:  # type: ignore[no-untyped-def]
    agent = make_agent(world, repo)
    world.break_worker()
    assert (await agent.check_once()).action == "pending"
    opened = await agent.check_once()
    assert opened.action == "opened"
    assert opened.incident_id == "INC-001"

    for _ in range(3):
        result = await agent.check_once()
        assert result.action == "updated"
        assert result.incident_id == "INC-001"

    incidents = repo.list()
    assert len(incidents) == 1
    incident = incidents[0]
    assert incident.status == "open"
    assert incident.system_id == "fake"
    assert incident.affected_services == ["api", "worker"]
    assert any("worker: dependency 'db' unreachable" in s for s in incident.symptoms)
    assert any("end-to-end verification failed" in s for s in incident.symptoms)
    # Fields owned by later phases stay at their defaults.
    assert incident.root_cause_candidates == []
    assert incident.proposed_action is None
    assert incident.safety_decision == "pending"
    assert incident.recovery_status == "not_started"
    assert incident.verification_status == "not_started"


@pytest.mark.anyio
async def test_incident_resolves_after_consecutive_clean_checks(world, repo) -> None:  # type: ignore[no-untyped-def]
    agent = make_agent(world, repo)
    world.break_worker()
    await agent.check_once()
    await agent.check_once()
    world.heal()
    assert (await agent.check_once()).action == "none"
    assert (await agent.check_once()).action == "resolved"
    assert repo.get("INC-001").status == "resolved"  # type: ignore[union-attr]
    assert repo.get_open("fake") is None

    world.break_worker()  # a new failure after resolution is a new incident
    await agent.check_once()
    assert (await agent.check_once()).incident_id == "INC-002"


@pytest.mark.anyio
async def test_prometheus_outage_alone_neither_opens_nor_resolves(world, repo) -> None:  # type: ignore[no-untyped-def]
    agent = make_agent(world, repo)
    world.prometheus_up = False
    for _ in range(5):
        assert (await agent.check_once()).action == "skipped"
    assert repo.list() == []

    # Health checks still detect a failure without Prometheus.
    world.health["worker"] = 503
    await agent.check_once()
    assert (await agent.check_once()).action == "opened"


# --- database and API -----------------------------------------------------------------------


def test_incident_api_lists_and_gets(repo) -> None:  # type: ignore[no-untyped-def]
    created = repo.create("fake", ["api"], ["api: health check failed (HTTP 503)"], "2026-01-01T00:00:00.000+00:00")
    app = create_app(registry=SystemRegistry({"fake": SYSTEM}), http=httpx.AsyncClient(), incidents=repo)
    with TestClient(app) as client:
        listing = client.get("/api/incidents").json()
        assert [i["incident_id"] for i in listing] == [created.incident_id]
        one = client.get("/api/incidents/INC-001").json()
        assert one["affected_services"] == ["api"]
        assert one["status"] == "open"
        assert one["safety_decision"] == "pending"
        assert client.get("/api/incidents/INC-999").status_code == 404
        assert client.get("/api/incidents?status=resolved").json() == []
