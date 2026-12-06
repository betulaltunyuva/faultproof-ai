"""Unit tests for the file-processing API, worker and result service (in-memory Redis, no Docker)."""

from __future__ import annotations

import asyncio
import hashlib

import httpx
import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from api import app as api_module
from common.observability import ChaosConfig
from common.queue import HEARTBEAT_KEY, QUEUE_KEY, job_key
from result import app as result_module
from worker import app as worker_module


def sample(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def result_transport(fake_redis, down: bool = False):  # type: ignore[no-untyped-def]
    """The Result Service as the API sees it over HTTP (backed by the same in-memory Redis)."""

    def handler(request: httpx.Request) -> httpx.Response:
        if down:
            raise httpx.ConnectError("result service is down")
        if request.url.path == "/health":
            return httpx.Response(200)
        job_id = request.url.path.rsplit("/", 1)[-1]
        record = fake_redis.hashes.get(job_key(job_id))
        return httpx.Response(200, json={"id": job_id, **record}) if record else httpx.Response(404, json={"error": "not_found", "status": "missing"})

    return httpx.MockTransport(handler)


@pytest.fixture
def api(fake_redis, monkeypatch):  # type: ignore[no-untyped-def]
    monkeypatch.setattr(api_module, "TEST_TIMEOUT_S", 0.3)
    api_module.app.state.redis = fake_redis
    api_module.app.state.http = httpx.AsyncClient(transport=result_transport(fake_redis))
    api_module.app.state.chaos = ChaosConfig()
    return TestClient(api_module.app)


# --- API -------------------------------------------------------------------------------------


def test_a_file_is_queued_as_a_job(api, fake_redis) -> None:  # type: ignore[no-untyped-def]
    resp = api.post("/files", json={"name": "a.txt", "content": "one two\nthree", "operation": "wordcount"})
    assert resp.status_code == 202
    job_id = resp.json()["id"]
    assert fake_redis.lists[QUEUE_KEY] == [job_id] and fake_redis.hashes[job_key(job_id)]["status"] == "queued"
    assert api.get(f"/files/{job_id}").json()["status"] == "queued"  # read through the result service
    assert api.get("/files/unknown").status_code == 404


def test_hostile_or_oversized_input_is_rejected(api) -> None:  # type: ignore[no-untyped-def]
    assert api.post("/files", json={"name": "../../etc/passwd"}).status_code == 422
    assert api.post("/files", json={"operation": "rm -rf"}).status_code == 422
    assert api.post("/files", json={"content": "x" * 5000}).status_code == 422


def test_health_needs_queue_worker_and_result_service(api, fake_redis) -> None:  # type: ignore[no-untyped-def]
    fake_redis.keys[HEARTBEAT_KEY] = "now"
    ok = api.get("/health")
    assert ok.status_code == 200 and ok.json()["dependencies"] == {"queue": "up", "worker": "alive", "result": "up"}
    del fake_redis.keys[HEARTBEAT_KEY]
    assert api.get("/health").json()["dependencies"]["worker"] == "no heartbeat"
    assert sample("dependency_up", service="api", dependency="worker") == 0.0
    fake_redis.keys[HEARTBEAT_KEY] = "now"
    api_module.app.state.http = httpx.AsyncClient(transport=result_transport(fake_redis, down=True))
    down = api.get("/health")
    assert down.status_code == 503 and down.json()["dependencies"]["result"] == "down" and sample("dependency_up", service="api", dependency="result") == 0.0
    fake_redis.down = True
    assert api.get("/health").json()["dependencies"] == {"queue": "down"}


def test_process_test_is_end_to_end(api, fake_redis) -> None:  # type: ignore[no-untyped-def]
    fake_redis.status_on_push = "done"  # a healthy worker
    assert api.get("/process-test").json()["ok"] is True
    fake_redis.status_on_push = "failed"
    resp = api.get("/process-test")
    assert resp.status_code == 502 and resp.json()["error"] == "job_failed"
    fake_redis.status_on_push = None  # nobody consumes the queue
    resp = api.get("/process-test")
    assert resp.status_code == 504 and resp.json()["error"] == "job_not_processed"
    errors = api.get("/logs", params={"level": "ERROR"}).json()["records"]
    assert any(r["event"] == "dependency_unreachable" and r["dependency"] == "worker" for r in errors)


def test_process_test_names_the_result_service_when_it_is_down(api, fake_redis) -> None:  # type: ignore[no-untyped-def]
    api_module.app.state.http = httpx.AsyncClient(transport=result_transport(fake_redis, down=True))
    resp = api.get("/process-test")
    assert resp.status_code == 503 and resp.json()["upstream"] == "result"
    assert any(r["dependency"] == "result" for r in api.get("/logs", params={"level": "ERROR"}).json()["records"])
    fake_redis.down = True
    assert api.get("/process-test").status_code == 503


def test_chaos_and_metrics_work_like_in_every_other_system(api) -> None:  # type: ignore[no-untyped-def]
    assert api.post("/chaos", json={"error_rate": 1.0}).status_code == 200
    assert api.post("/files", json={}).status_code == 500
    assert api.delete("/chaos").json() == {"error_rate": 0.0, "latency_ms": 0}
    assert api.post("/files", json={}).status_code == 202
    assert 'route="/files"' in api.get("/metrics").text


# --- worker ----------------------------------------------------------------------------------


def run(coro):  # type: ignore[no-untyped-def]
    return asyncio.run(coro)


def queued(fake_redis, job_id: str = "j1", content: str = "alpha beta\ngamma", operation: str = "checksum") -> str:  # type: ignore[no-untyped-def]
    fake_redis.hashes[job_key(job_id)] = {"status": "queued", "request_id": "req-1", "content": content, "operation": operation}
    return job_id


@pytest.fixture
def worker(fake_redis, monkeypatch):  # type: ignore[no-untyped-def]
    monkeypatch.setattr(worker_module, "WORK_DELAY_S", 0.0)
    worker_module.app.state.redis = fake_redis
    worker_module.app.state.chaos = ChaosConfig()
    return worker_module


def test_the_worker_computes_the_real_result(worker, fake_redis) -> None:  # type: ignore[no-untyped-def]
    labels = {"service": "worker", "method": "JOB", "route": "process_file", "status": "200"}
    before = sample("http_requests_total", **labels)
    assert run(worker.process(fake_redis, queued(fake_redis), ChaosConfig())) is True
    record = fake_redis.hashes[job_key("j1")]
    assert record["status"] == "done" and record["result"] == hashlib.sha256(b"alpha beta\ngamma").hexdigest()
    assert sample("http_requests_total", **labels) == before + 1
    run(worker.process(fake_redis, queued(fake_redis, "j2", operation="wordcount"), ChaosConfig()))
    assert fake_redis.hashes[job_key("j2")]["result"] == "lines=2 words=3"


def test_an_injected_fault_fails_the_job_while_the_worker_stays_up(worker, fake_redis) -> None:  # type: ignore[no-untyped-def]
    labels = {"service": "worker", "method": "JOB", "route": "process_file", "status": "500"}
    before = sample("http_requests_total", **labels)
    assert run(worker.process(fake_redis, queued(fake_redis), ChaosConfig(error_rate=1.0))) is False
    assert fake_redis.hashes[job_key("j1")]["status"] == "failed" and "result" not in fake_redis.hashes[job_key("j1")]
    assert sample("http_requests_total", **labels) == before + 1
    assert any(r["event"] == "injected_fault" for r in worker.logger.records(10, "ERROR"))


def test_latency_chaos_slows_the_jobs(worker, fake_redis) -> None:  # type: ignore[no-untyped-def]
    labels = {"service": "worker", "method": "JOB", "route": "process_file"}
    before = sample("http_request_duration_seconds_sum", **labels)
    run(worker.process(fake_redis, queued(fake_redis), ChaosConfig(latency_ms=150)))
    assert sample("http_request_duration_seconds_sum", **labels) - before >= 0.14


def test_worker_health(worker, fake_redis) -> None:  # type: ignore[no-untyped-def]
    class Task:
        def __init__(self, finished: bool) -> None:
            self._finished = finished

        def done(self) -> bool:
            return self._finished

    client = TestClient(worker.app)
    worker.app.state.tasks = [Task(False), Task(False)]
    assert client.get("/health").status_code == 200
    fake_redis.down = True
    assert client.get("/health").status_code == 503
    fake_redis.down = False
    worker.app.state.tasks = [Task(True), Task(False)]
    assert client.get("/health").json()["consumer"] == "stopped"


# --- result service ---------------------------------------------------------------------------


def test_result_service(fake_redis) -> None:  # type: ignore[no-untyped-def]
    result_module.app.state.redis = fake_redis
    result_module.app.state.chaos = ChaosConfig()
    client = TestClient(result_module.app)
    fake_redis.hashes[job_key("j9")] = {"status": "done", "result": "abc", "content": "secret-ish raw content", "operation": "checksum"}
    body = client.get("/results/j9").json()
    assert body["status"] == "done" and body["result"] == "abc" and "content" not in body  # the raw content is not served
    assert client.get("/results/none").status_code == 404
    assert client.get("/health").status_code == 200
    fake_redis.down = True
    assert client.get("/results/j9").status_code == 503 and client.get("/health").status_code == 503


# --- signals for the platform's async-failure analysis -------------------------------------------------------------------------


def test_a_success_stamps_the_last_success_time_and_a_failure_does_not(worker, fake_redis) -> None:  # type: ignore[no-untyped-def]
    run(worker.process(fake_redis, queued(fake_redis), ChaosConfig(error_rate=1.0)))
    stamp = sample("fileproc_last_success_timestamp_seconds", service="worker")
    run(worker.process(fake_redis, queued(fake_redis, "j2"), ChaosConfig()))
    assert sample("fileproc_last_success_timestamp_seconds", service="worker") > stamp


def test_the_oldest_pending_job_age_is_measured_from_the_tail_of_the_queue(worker, fake_redis) -> None:  # type: ignore[no-untyped-def]
    assert run(worker._oldest_pending_age(fake_redis)) == 0.0  # empty queue
    fake_redis.lists[QUEUE_KEY] = ["new", "old"]  # lpush puts new jobs at the head; the next one to be taken is the tail
    fake_redis.hashes[job_key("old")] = {"created_at": "2020-01-01T00:00:00+00:00"}
    fake_redis.hashes[job_key("new")] = {"created_at": "2999-01-01T00:00:00+00:00"}
    assert run(worker._oldest_pending_age(fake_redis)) > 1e8


def test_retries_put_the_job_back_without_running_it_twice_successfully(worker, fake_redis, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    monkeypatch.setattr(worker, "MAX_RETRIES", 2)
    before = sample("files_retried_total", service="worker")
    jid = queued(fake_redis)
    fake_redis.lists[QUEUE_KEY] = []
    assert run(worker.process(fake_redis, jid, ChaosConfig(error_rate=1.0))) is False
    assert fake_redis.lists[QUEUE_KEY] == [jid] and fake_redis.hashes[job_key(jid)]["status"] == "queued" and fake_redis.hashes[job_key(jid)]["attempts"] == "1"
    run(worker.process(fake_redis, jid, ChaosConfig(error_rate=1.0)))
    run(worker.process(fake_redis, jid, ChaosConfig(error_rate=1.0)))  # third failure: the retry budget is used up
    assert fake_redis.hashes[job_key(jid)]["status"] == "failed" and sample("files_retried_total", service="worker") == before + 2
