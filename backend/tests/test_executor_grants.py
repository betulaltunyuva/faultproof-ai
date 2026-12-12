"""The recovery executor acts only on the backend's signed grants, and carries out one action id at most once (also under concurrency)."""

from __future__ import annotations

import base64
import json
import sqlite3
import threading
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.schemas.incident import ProposedAction
from app.security.gate import ActionDenied, ActionGate
from app.security.grant import GRANT_HEADER, GrantKeyError, GrantSigner, load_or_create_key
from app.tools.executor_client import ExecutorClient
from executor.app import RecoveryExecutor, create_app
from executor.audit import AuditLog
from executor.grant import GrantVerifier
from executor.grant import load_or_create_key as executor_load_key
from executor.models import ActionRequest
from tests.grant_helpers import TEST_KEY, signer, verifier
from tests.test_recovery_executor import POLICY, FakeDocker

pytestmark = pytest.mark.anyio

BODY = {"action": "restart", "target": "fake-db", "incident_id": "INC-007", "action_id": "ACT-grant0000001"}


def sign(body: dict = BODY, **kw) -> str:  # type: ignore[type-arg, no-untyped-def]
    return signer(**kw).sign(action=body["action"], target=body["target"], incident_id=body["incident_id"], action_id=body["action_id"])


@pytest.fixture
def docker() -> FakeDocker:
    return FakeDocker()


@pytest.fixture
def client(docker: FakeDocker, tmp_path: Path) -> TestClient:
    return TestClient(create_app(policy=POLICY, docker=docker, audit=AuditLog(tmp_path / "audit.db"), grants=verifier()))


def post(client: TestClient, grant: str | None, body: dict = BODY) -> httpx.Response:  # type: ignore[type-arg]
    return client.post("/actions", json=body, headers={GRANT_HEADER: grant} if grant is not None else {})


# --- authorisation --------------------------------------------------------------------------------------------------------


def test_a_valid_grant_from_the_backend_is_carried_out(client: TestClient, docker: FakeDocker) -> None:
    resp = post(client, sign())
    assert resp.status_code == 200 and resp.json()["status"] == "executed" and docker.restarted == ["fake-db"]


def test_a_direct_call_without_a_grant_is_refused_and_audited(client: TestClient, docker: FakeDocker) -> None:
    resp = post(client, None)
    assert resp.status_code == 403 and resp.json()["status"] == "rejected" and "no grant" in resp.json()["detail"]
    assert docker.restarted == []
    log = client.get("/requests").json()
    assert [(r["status"], r["action_id"]) for r in log] == [("rejected", "ACT-grant0000001")]


@pytest.mark.parametrize(
    "grant, reason",
    [
        ("", "no grant"),
        ("not-a-grant", "malformed grant"),
        ("v1.!!!.???", "malformed grant"),
        ("v2.e30.AAAA", "malformed grant"),
    ],
)
def test_malformed_grants_are_refused(client: TestClient, docker: FakeDocker, grant: str, reason: str) -> None:
    resp = post(client, grant)
    assert resp.status_code == 403 and reason in resp.json()["detail"] and docker.restarted == []


def test_a_grant_whose_content_was_changed_is_refused(client: TestClient, docker: FakeDocker) -> None:
    _, body, mac = sign().split(".")
    payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    payload["tgt"] = "fake-api"  # an attacker re-targets a real grant
    forged_body = base64.urlsafe_b64encode(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).rstrip(b"=").decode()
    resp = post(client, f"v1.{forged_body}.{mac}", {**BODY, "target": "fake-api"})
    assert resp.status_code == 403 and "invalid grant signature" in resp.json()["detail"] and docker.restarted == []


def test_a_grant_signed_with_another_key_is_refused(client: TestClient, docker: FakeDocker) -> None:
    other = GrantSigner(b"another-key-that-is-long-enough-0123456789").sign(action="restart", target="fake-db", incident_id="INC-007", action_id="ACT-grant0000001")
    resp = post(client, other)
    assert resp.status_code == 403 and "invalid grant signature" in resp.json()["detail"] and docker.restarted == []


@pytest.mark.parametrize(
    "field, value, what",
    [("target", "fake-api", "target"), ("action", "rollback_config", "action"), ("incident_id", "INC-008", "incident"), ("action_id", "ACT-grant0000002", "action id")],
)
def test_a_grant_is_valid_only_for_the_action_it_names(client: TestClient, docker: FakeDocker, field: str, value: str, what: str) -> None:
    resp = post(client, sign(), {**BODY, field: value})
    assert resp.status_code == 403 and f"issued for another {what}" in resp.json()["detail"] and docker.restarted == []


def test_an_expired_grant_is_refused(docker: FakeDocker, tmp_path: Path) -> None:
    now = [1_000_000.0]
    app = create_app(policy=POLICY, docker=docker, audit=AuditLog(tmp_path / "a.db"), grants=verifier(clock=lambda: now[0]))
    grant = sign(clock=lambda: now[0])  # valid for 60 s
    now[0] += 61
    resp = post(TestClient(app), grant)
    assert resp.status_code == 403 and "expired" in resp.json()["detail"] and docker.restarted == []


def test_a_grant_that_claims_a_long_life_is_refused(client: TestClient, docker: FakeDocker) -> None:
    resp = post(client, sign(ttl_s=3600))
    assert resp.status_code == 403 and "too long a life" in resp.json()["detail"] and docker.restarted == []


def test_a_granted_action_needs_an_action_id(client: TestClient, docker: FakeDocker) -> None:
    body = {k: v for k, v in BODY.items() if k != "action_id"}
    resp = client.post("/actions", json=body, headers={GRANT_HEADER: sign()})
    assert resp.status_code == 403 and "needs an action id" in resp.json()["detail"] and docker.restarted == []


def test_a_used_grant_cannot_be_replayed(client: TestClient, docker: FakeDocker) -> None:
    grant = sign()
    assert post(client, grant).json()["status"] == "executed"
    again = post(client, grant).json()
    assert again["status"] == "noop" and "duplicate action_id" in again["detail"] and docker.restarted == ["fake-db"]


def test_a_refused_request_does_not_use_up_the_action_id_of_the_real_one(client: TestClient, docker: FakeDocker) -> None:
    assert post(client, None).status_code == 403  # someone guesses the next action id and sends it without a grant
    assert post(client, sign()).json()["status"] == "executed" and docker.restarted == ["fake-db"]


async def test_the_backend_client_reads_a_refusal_as_rejected_not_as_an_outage(tmp_path: Path, docker: FakeDocker) -> None:
    app = create_app(policy=POLICY, docker=docker, audit=AuditLog(tmp_path / "a.db"), grants=verifier())
    client = ExecutorClient(httpx.AsyncClient(transport=httpx.ASGITransport(app=app)), "http://executor.test")
    refused = await client.execute("restart", "fake-db", "INC-007", "ACT-grant0000001")
    assert refused.status == "rejected" and "no grant" in refused.detail
    done = await client.execute("restart", "fake-db", "INC-007", "ACT-grant0000001", grant=sign())
    assert done.status == "executed" and docker.restarted == ["fake-db"]


# --- the action gate is the only place that signs ---------------------------------------------------------------------


def test_the_gate_signs_a_grant_only_after_it_let_the_action_through() -> None:
    from tests.test_recovery_pipeline import make_system

    system = make_system()
    action = ProposedAction(type="restart", target="fake-db")
    gate = ActionGate(None, signer=signer())
    with pytest.raises(ActionDenied):  # Safety never approved it: no ticket, no grant
        gate.authorize(system, "INC-007", 1, action, "ACT-grant0000001")
    gate.issue("INC-007", 1, action, needs_human=False)
    with pytest.raises(ActionDenied, match="no_action_id"):
        gate.authorize(system, "INC-007", 1, action)
    grant = gate.authorize(system, "INC-007", 1, action, "ACT-grant0000001")
    request = ActionRequest(action="restart", target="fake-db", incident_id="INC-007", action_id="ACT-grant0000001")
    assert grant is not None and verifier().check(grant, request) is None
    with pytest.raises(ActionDenied, match="ticket_already_used"):  # one approval, one grant
        gate.authorize(system, "INC-007", 1, action, "ACT-grant0000002")
    assert ActionGate(None).signs is False


# --- at most once, even at the same moment ------------------------------------------------------------------------------


class SlowDocker(FakeDocker):
    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()

    def restart(self, container: str, timeout_s: int = 10) -> str:
        time.sleep(0.2)  # a real restart takes a while: the window in which a check-then-insert would let a twin through
        with self._lock:
            return super().restart(container, timeout_s)


def _race(executors: list[RecoveryExecutor], grant: str, n: int = 8) -> list[str]:
    request = ActionRequest(**BODY)
    barrier = threading.Barrier(n)
    results: list[str] = []

    def worker(i: int) -> None:
        barrier.wait()
        results.append(executors[i % len(executors)].handle(request, grant).status)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return results


def test_the_same_action_id_sent_at_the_same_moment_is_carried_out_once(tmp_path: Path) -> None:
    docker = SlowDocker()
    executor = RecoveryExecutor(POLICY, docker, AuditLog(tmp_path / "a.db"), httpx.Client(), verifier())
    results = _race([executor], sign())
    assert docker.restarted == ["fake-db"] and sorted(results) == ["executed"] + ["noop"] * 7


def test_two_executor_processes_on_one_audit_log_still_carry_it_out_once(tmp_path: Path) -> None:
    docker = SlowDocker()
    executors = [RecoveryExecutor(POLICY, docker, AuditLog(tmp_path / "shared.db"), httpx.Client(), verifier()) for _ in range(2)]
    results = _race(executors, sign())
    assert docker.restarted == ["fake-db"] and results.count("executed") == 1


def test_action_ids_in_an_audit_log_from_before_the_reservation_table_stay_used(tmp_path: Path, docker: FakeDocker) -> None:
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as conn:  # the schema of earlier versions, with one executed action
        conn.execute(
            "CREATE TABLE executor_requests (id INTEGER PRIMARY KEY AUTOINCREMENT, received_at TEXT NOT NULL, action TEXT, target TEXT,"
            " incident_id TEXT, status TEXT NOT NULL, detail TEXT NOT NULL, action_id TEXT)"
        )
        conn.execute("INSERT INTO executor_requests VALUES (1, '2026-01-01', 'restart', 'fake-db', 'INC-007', 'executed', 'ok', 'ACT-grant0000001')")
    client = TestClient(create_app(policy=POLICY, docker=docker, audit=AuditLog(db), grants=verifier()))
    again = post(client, sign()).json()
    assert again["status"] == "noop" and "first request ended as 'executed'" in again["detail"] and docker.restarted == []


# --- the shared key -------------------------------------------------------------------------------------------------------


def test_the_key_file_is_created_once_and_both_sides_read_the_same_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FAULTPROOF_EXECUTOR_KEY", raising=False)
    monkeypatch.setenv("FAULTPROOF_EXECUTOR_KEY_FILE", str(tmp_path / "keys" / "executor.key"))
    first = load_or_create_key(tmp_path / "unused")
    assert len(first) >= 32 and executor_load_key(tmp_path / "unused") == first and load_or_create_key(tmp_path / "unused") == first
    assert [p.name for p in (tmp_path / "keys").iterdir()] == ["executor.key"]  # no temporary file left behind
    request = ActionRequest(**BODY)
    grant = GrantSigner(first).sign(action="restart", target="fake-db", incident_id="INC-007", action_id="ACT-grant0000001")
    assert GrantVerifier(executor_load_key(tmp_path / "unused")).check(grant, request) is None


def test_the_key_from_the_environment_wins_and_a_short_one_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FAULTPROOF_EXECUTOR_KEY", TEST_KEY.decode())
    assert load_or_create_key(tmp_path / "k") == TEST_KEY and not (tmp_path / "k").exists()
    monkeypatch.setenv("FAULTPROOF_EXECUTOR_KEY", "short")
    with pytest.raises(GrantKeyError):
        load_or_create_key(tmp_path / "k")
