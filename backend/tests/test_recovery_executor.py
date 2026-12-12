"""Recovery executor with a fake Docker (no Docker needed)."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from executor.app import create_app
from executor.audit import AuditLog
from executor.docker_ops import DockerError
from executor.policy import AllowedContainer, Policy
from tests.grant_helpers import GrantingClient, verifier

REPO_ROOT = Path(__file__).resolve().parents[2]


class FakeDocker:
    def __init__(self) -> None:
        self.containers: dict[str, dict[str, str]] = {
            "fake-db": {"faultproof.managed": "true"},
            "fake-api": {"faultproof.managed": "true"},
            "fake-unmanaged": {},  # exists, allow-listed in YAML, but missing the managed label
            "fp-prometheus": {},  # infrastructure container, not part of any system
        }
        self.restarted: list[str] = []
        self.status_after_restart = "running"
        self.broken = False

    def labels(self, container: str) -> dict[str, str] | None:
        if self.broken:
            raise DockerError("daemon not reachable")
        return self.containers.get(container)

    def restart(self, container: str, timeout_s: int = 10) -> str:
        if self.broken:
            raise DockerError("daemon not reachable")
        self.restarted.append(container)
        return self.status_after_restart


POLICY = Policy(
    {
        "fake-db": AllowedContainer("fake", "db", frozenset({"restart"}), None),
        "fake-api": AllowedContainer("fake", "api", frozenset({"restart", "rollback_config"}), "http://api.test"),
        "fake-unmanaged": AllowedContainer("fake", "x", frozenset({"restart"}), None),
        "fake-ghost": AllowedContainer("fake", "ghost", frozenset({"restart"}), None),  # allow-listed, not running
    }
)


class Chaos:
    """Fake /chaos endpoint of fake-api."""

    def __init__(self) -> None:
        self.state = {"error_rate": 0.5, "latency_ms": 0}
        self.stuck = False
        self.calls: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request.method)
        if request.method == "DELETE" and not self.stuck:
            self.state = {"error_rate": 0.0, "latency_ms": 0}
        return httpx.Response(200, json=self.state)


@pytest.fixture
def docker() -> FakeDocker:
    return FakeDocker()


@pytest.fixture
def chaos() -> Chaos:
    return Chaos()


@pytest.fixture
def client(docker, chaos, tmp_path) -> TestClient:  # type: ignore[no-untyped-def]
    app = create_app(
        policy=POLICY,
        docker=docker,
        audit=AuditLog(tmp_path / "audit.db"),
        http=httpx.Client(transport=httpx.MockTransport(chaos.handler)),
        grants=verifier(),
    )
    return GrantingClient(app)


def post(client: TestClient, **body):  # type: ignore[no-untyped-def]
    return client.post("/actions", json=body)


def test_restart_of_allowed_managed_container_is_executed(client, docker) -> None:  # type: ignore[no-untyped-def]
    body = post(client, action="restart", target="fake-db", incident_id="INC-001").json()
    assert body["status"] == "executed"
    assert docker.restarted == ["fake-db"]


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ({"action": "restart", "target": "fp-prometheus"}, "not a service container"),  # not allow-listed
        ({"action": "restart", "target": "no-such-thing"}, "not a service container"),
        ({"action": "rollback_config", "target": "fake-db"}, "not in allowed_actions"),  # action not allowed
        ({"action": "restart", "target": "fake-unmanaged"}, "not managed"),  # label missing
        ({"action": "restart", "target": "fake-ghost"}, "does not exist"),
        ({"action": "restart"}, "needs a target"),
    ],
)
def test_unsafe_requests_are_rejected_and_nothing_is_touched(client, docker, body, reason) -> None:  # type: ignore[no-untyped-def]
    result = post(client, **body).json()
    assert result["status"] == "rejected"
    assert reason in result["detail"]
    assert docker.restarted == []


def test_no_action_does_nothing(client, docker, chaos) -> None:  # type: ignore[no-untyped-def]
    assert post(client, action="no_action", target="fake-db").json()["status"] == "noop"
    assert docker.restarted == [] and chaos.calls == []


def test_restart_that_does_not_end_up_running_is_reported_as_failed(client, docker) -> None:  # type: ignore[no-untyped-def]
    docker.status_after_restart = "exited"
    assert post(client, action="restart", target="fake-db").json()["status"] == "failed"


def test_docker_outage_is_reported_as_failed(client, docker) -> None:  # type: ignore[no-untyped-def]
    docker.broken = True
    result = post(client, action="restart", target="fake-db").json()
    assert result["status"] == "failed" and "docker error" in result["detail"]


def test_rollback_config_resets_chaos_settings(client, chaos) -> None:  # type: ignore[no-untyped-def]
    result = post(client, action="rollback_config", target="fake-api").json()
    assert result["status"] == "executed"
    assert chaos.state == {"error_rate": 0.0, "latency_ms": 0}


def test_rollback_config_that_does_not_take_effect_fails(client, chaos) -> None:  # type: ignore[no-untyped-def]
    chaos.stuck = True
    assert post(client, action="rollback_config", target="fake-api").json()["status"] == "failed"


@pytest.mark.parametrize(
    "body",
    [
        {"action": "restart", "target": "fake-db; rm -rf /"},  # shell-looking target
        {"action": "restart", "target": "fake-db", "command": "docker rm -f demo-redis"},  # extra field
        {"action": "exec", "target": "fake-db"},  # unknown action
        {"action": "restart", "target": "fake-db", "incident_id": "not-an-id"},
        ["restart", "fake-db"],
    ],
)
def test_malformed_requests_are_refused_and_audited(client, docker, body) -> None:  # type: ignore[no-untyped-def]
    resp = client.post("/actions", json=body)
    assert resp.status_code == 422 and resp.json()["status"] == "rejected"
    assert docker.restarted == []
    log = client.get("/requests").json()
    assert log[0]["status"] == "rejected" and log[0]["detail"].startswith("malformed request")


def test_not_json_is_refused(client) -> None:  # type: ignore[no-untyped-def]
    resp = client.post("/actions", content=b"restart everything", headers={"content-type": "application/json"})
    assert resp.status_code == 422


@pytest.mark.parametrize("content_type", [None, "text/plain", "application/x-www-form-urlencoded"])
def test_non_json_content_type_is_refused_even_with_a_valid_body(client, docker, content_type) -> None:  # type: ignore[no-untyped-def]
    # A cross-site "simple" POST from a browser cannot set application/json without a CORS preflight.
    headers = {"content-type": content_type} if content_type else {}
    resp = client.post("/actions", content=b'{"action": "restart", "target": "fake-db"}', headers=headers)
    assert resp.status_code == 415 and resp.json()["status"] == "rejected"
    assert docker.restarted == []
    assert client.get("/requests").json()[0]["detail"].startswith("unsupported content type")


def test_every_request_is_audited_with_its_outcome(client) -> None:  # type: ignore[no-untyped-def]
    post(client, action="restart", target="fake-db", incident_id="INC-007")
    post(client, action="restart", target="fp-prometheus", incident_id="INC-007")
    post(client, action="no_action")
    log = client.get("/requests").json()
    assert [(r["action"], r["target"], r["status"]) for r in reversed(log)] == [
        ("restart", "fake-db", "executed"),
        ("restart", "fp-prometheus", "rejected"),
        ("no_action", None, "noop"),
    ]
    assert all(r["detail"] and r["received_at"] for r in log)
    assert [r["incident_id"] for r in client.get("/requests", params={"incident_id": "INC-007"}).json()] == ["INC-007", "INC-007"]


def test_container_info(client) -> None:  # type: ignore[no-untyped-def]
    assert client.get("/containers/fake-db").json() == {"name": "fake-db", "exists": True, "managed": True, "in_allow_list": True}
    assert client.get("/containers/fp-prometheus").json() == {
        "name": "fp-prometheus", "exists": True, "managed": False, "in_allow_list": False,
    }
    assert client.get("/containers/nothing").json()["exists"] is False
    assert client.get("/containers/bad name").status_code == 422


def test_allow_list_is_read_from_the_real_system_definition() -> None:
    policy = Policy.from_directory(REPO_ROOT / "systems")
    redis = policy.lookup("demo-redis")
    assert redis is not None and redis.actions == {"restart"} and redis.base_url is None
    inventory = policy.lookup("demo-inventory")
    assert inventory is not None and "rollback_config" in inventory.actions and inventory.base_url
    assert policy.lookup("fp-prometheus") is None
