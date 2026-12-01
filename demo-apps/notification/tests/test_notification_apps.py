"""Unit tests for the notification API and worker (in-memory Redis, no Docker)."""

from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from redis.exceptions import ConnectionError as RedisConnectionError

from api import app as api_module
from common.observability import ChaosConfig
from common.queue import HEARTBEAT_KEY, QUEUE_KEY, record_key
from worker import app as worker_module


@pytest.fixture
def api(fake_redis, monkeypatch):  # type: ignore[no-untyped-def]
    monkeypatch.setattr(api_module, "NOTIFY_TEST_TIMEOUT_S", 0.3)
    api_module.app.state.redis = fake_redis
    api_module.app.state.chaos = ChaosConfig()
    return TestClient(api_module.app)


def sample(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


# --- API -------------------------------------------------------------------------------------


def test_post_notification_is_queued(api, fake_redis) -> None:  # type: ignore[no-untyped-def]
    resp = api.post("/notifications", json={"recipient": "a@b.c", "channel": "sms", "message": "hi"})
    assert resp.status_code == 202
    notification_id = resp.json()["id"]
    assert fake_redis.lists[QUEUE_KEY] == [notification_id]
    assert fake_redis.hashes[record_key(notification_id)]["status"] == "queued"
    assert fake_redis.hashes[record_key(notification_id)]["channel"] == "sms"


def test_invalid_channel_is_rejected(api) -> None:  # type: ignore[no-untyped-def]
    assert api.post("/notifications", json={"channel": "pigeon"}).status_code == 422


def test_get_notification(api) -> None:  # type: ignore[no-untyped-def]
    notification_id = api.post("/notifications", json={}).json()["id"]
    body = api.get(f"/notifications/{notification_id}").json()
    assert body["status"] == "queued" and body["id"] == notification_id
    assert api.get("/notifications/unknown").status_code == 404


def test_health_ok_with_live_worker(api, fake_redis) -> None:  # type: ignore[no-untyped-def]
    fake_redis.keys[HEARTBEAT_KEY] = "now"
    resp = api.get("/health")
    assert resp.status_code == 200
    assert resp.json()["dependencies"] == {"queue": "up", "worker": "alive"}
    assert sample("dependency_up", service="api", dependency="worker") == 1.0


def test_health_fails_without_worker_heartbeat(api) -> None:  # type: ignore[no-untyped-def]
    resp = api.get("/health")
    assert resp.status_code == 503
    assert resp.json()["dependencies"]["worker"] == "no heartbeat"
    assert sample("dependency_up", service="api", dependency="worker") == 0.0
    errors = api.get("/logs", params={"level": "ERROR"}).json()["records"]
    assert any(r["event"] == "health_check_failed" and r["dependency"] == "worker" for r in errors)


def test_health_and_enqueue_fail_when_queue_is_down(api, fake_redis) -> None:  # type: ignore[no-untyped-def]
    fake_redis.down = True
    resp = api.get("/health")
    assert resp.status_code == 503 and resp.json()["dependencies"] == {"queue": "down"}
    assert sample("dependency_up", service="api", dependency="queue") == 0.0
    posted = api.post("/notifications", json={})
    assert posted.status_code == 503 and posted.json()["error"] == "queue_unavailable"
    errors = api.get("/logs", params={"level": "ERROR"}).json()["records"]
    assert any(r["event"] == "queue_error" and r["dependency"] == "queue" for r in errors)


def test_notify_test_succeeds_when_worker_processes(api, fake_redis) -> None:  # type: ignore[no-untyped-def]
    fake_redis.process_on_push = True
    resp = api.get("/notify-test")
    assert resp.status_code == 200 and resp.json()["ok"] is True


def test_notify_test_times_out_without_worker(api) -> None:  # type: ignore[no-untyped-def]
    resp = api.get("/notify-test")
    assert resp.status_code == 504
    assert resp.json()["error"] == "notification_not_processed"
    errors = api.get("/logs", params={"level": "ERROR"}).json()["records"]
    assert any(r["event"] == "dependency_unreachable" and r["dependency"] == "worker" for r in errors)


def test_notify_test_reports_failed_notification(api, fake_redis) -> None:  # type: ignore[no-untyped-def]
    fake_redis.fail_on_push_status = "failed"
    resp = api.get("/notify-test")
    assert resp.status_code == 502 and resp.json()["error"] == "notification_failed"


def test_notify_test_fails_when_queue_is_down(api, fake_redis) -> None:  # type: ignore[no-untyped-def]
    fake_redis.down = True
    assert api.get("/notify-test").status_code == 503


def test_chaos_injects_and_clears_faults(api) -> None:  # type: ignore[no-untyped-def]
    assert api.post("/chaos", json={"error_rate": 1.0}).status_code == 200
    assert api.post("/notifications", json={}).status_code == 500
    assert api.get("/chaos").json()["error_rate"] == 1.0
    assert api.delete("/chaos").json() == {"error_rate": 0.0, "latency_ms": 0}
    assert api.post("/notifications", json={}).status_code == 202


def test_logs_have_stable_ids_and_metrics_are_exposed(api) -> None:  # type: ignore[no-untyped-def]
    api.post("/notifications", json={})
    records = api.get("/logs").json()["records"]
    assert records and all(r["id"].startswith("api-LOG-") for r in records)
    metrics = api.get("/metrics").text
    assert "http_requests_total" in metrics and 'route="/notifications"' in metrics


# --- worker ----------------------------------------------------------------------------------


def run(coro):  # type: ignore[no-untyped-def]
    return asyncio.run(coro)


@pytest.fixture
def worker(fake_redis, monkeypatch):  # type: ignore[no-untyped-def]
    monkeypatch.setattr(worker_module, "SEND_DELAY_S", 0.0)
    worker_module.app.state.redis = fake_redis
    worker_module.app.state.chaos = ChaosConfig()
    return worker_module


def queued(fake_redis, notification_id: str = "n1") -> str:  # type: ignore[no-untyped-def]
    fake_redis.hashes[record_key(notification_id)] = {"status": "queued", "request_id": "req-1"}
    return notification_id


def test_worker_processes_a_notification(worker, fake_redis) -> None:  # type: ignore[no-untyped-def]
    before = sample("http_requests_total", service="worker", method="JOB", route="process_notification", status="200")
    assert run(worker.process(fake_redis, queued(fake_redis), ChaosConfig())) is True
    assert fake_redis.hashes[record_key("n1")]["status"] == "sent"
    assert sample("http_requests_total", service="worker", method="JOB", route="process_notification", status="200") == before + 1


def test_worker_injected_fault_fails_the_notification(worker, fake_redis) -> None:  # type: ignore[no-untyped-def]
    before = sample("http_requests_total", service="worker", method="JOB", route="process_notification", status="500")
    assert run(worker.process(fake_redis, queued(fake_redis), ChaosConfig(error_rate=1.0))) is False
    assert fake_redis.hashes[record_key("n1")]["status"] == "failed"
    assert sample("http_requests_total", service="worker", method="JOB", route="process_notification", status="500") == before + 1
    errors = worker.logger.records(10, "ERROR")
    assert any(r["event"] == "injected_fault" for r in errors)


def test_worker_latency_chaos_slows_processing(worker, fake_redis) -> None:  # type: ignore[no-untyped-def]
    labels = {"service": "worker", "method": "JOB", "route": "process_notification"}
    before = sample("http_request_duration_seconds_sum", **labels)
    run(worker.process(fake_redis, queued(fake_redis), ChaosConfig(latency_ms=150)))
    assert sample("http_request_duration_seconds_sum", **labels) - before >= 0.14


def test_consumer_survives_a_queue_outage(worker, fake_redis) -> None:  # type: ignore[no-untyped-def]
    queued(fake_redis, "n2")
    fake_redis.brpop_script = [RedisConnectionError("refused"), "n2", asyncio.CancelledError()]

    async def scenario() -> None:
        original_sleep = asyncio.sleep

        async def quick_sleep(_: float) -> None:
            await original_sleep(0)

        worker_module.asyncio.sleep = quick_sleep  # type: ignore[assignment]
        try:
            with pytest.raises(asyncio.CancelledError):
                await worker.consume(worker.app)
        finally:
            worker_module.asyncio.sleep = original_sleep  # type: ignore[assignment]

    run(scenario())
    assert fake_redis.hashes[record_key("n2")]["status"] == "sent"  # processed after the outage
    events = [r["event"] for r in worker.logger.records(50)]
    assert "queue_error" in events and "queue_reconnected" in events


def test_worker_health_reflects_consumer_and_queue(worker, fake_redis) -> None:  # type: ignore[no-untyped-def]
    class Task:
        def __init__(self, finished: bool) -> None:
            self._finished = finished

        def done(self) -> bool:
            return self._finished

    client = TestClient(worker.app)
    worker.app.state.tasks = [Task(False), Task(False)]
    assert client.get("/health").status_code == 200

    fake_redis.down = True
    resp = client.get("/health")
    assert resp.status_code == 503 and resp.json()["dependencies"] == {"queue": "down"}
    assert sample("dependency_up", service="worker", dependency="queue") == 0.0

    fake_redis.down = False
    worker.app.state.tasks = [Task(True), Task(False)]
    resp = client.get("/health")
    assert resp.status_code == 503 and resp.json()["consumer"] == "stopped"


def test_worker_exposes_logs_metrics_and_chaos(worker) -> None:  # type: ignore[no-untyped-def]
    client = TestClient(worker.app)
    assert client.get("/metrics").status_code == 200
    assert client.get("/logs").json()["service"] == "worker"
    assert client.post("/chaos", json={"error_rate": 0.5, "latency_ms": 10}).json() == {"error_rate": 0.5, "latency_ms": 10}
    assert worker.app.state.chaos.error_rate == 0.5
    assert client.delete("/chaos").json()["error_rate"] == 0.0
