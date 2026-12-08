"""Release / rollback, the bad 1.5.0 deploy, the pool leak and the memory leak of the commerce demo (no Docker, no Redis)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY
from redis.exceptions import ConnectionError as RedisConnectionError

from common.release import ReleaseManager
from conftest import load_service


class _Logger:
    service = "svc"

    def __init__(self) -> None:
        self.records: list[tuple[str, str, dict]] = []

    def warning(self, event: str, **fields):  # type: ignore[no-untyped-def]
        self.records.append(("WARNING", event, fields))


def manager(path, **kw):  # type: ignore[no-untyped-def]
    return ReleaseManager("svc", kw.pop("logger", _Logger()), str(path), versions=["1.4.0", "1.5.0"], default="1.4.0")


def test_release_starts_on_the_good_version_without_history(tmp_path) -> None:  # type: ignore[no-untyped-def]
    info = manager(tmp_path / "r.json").info()
    assert info["current"] == "1.4.0" and info["previous"] is None
    assert [h["version"] for h in info["history"]] == ["1.4.0"] and info["history"][0]["deactivated_at"] is None


def test_deploy_then_rollback_returns_to_the_previous_version(tmp_path) -> None:  # type: ignore[no-untyped-def]
    log = _Logger()
    m = manager(tmp_path / "r.json", logger=log)
    deployed = m.activate("1.5.0")
    assert (deployed["current"], deployed["previous"]) == ("1.5.0", "1.4.0")
    assert deployed["history"][0]["deactivated_at"] is not None  # the closed period of 1.4.0 is what Safety later measures
    back = m.rollback()
    assert (back["current"], back["previous"]) == ("1.4.0", "1.5.0")
    assert [e for _, e, _ in log.records] == ["release_activated", "release_activated"]
    assert log.records[-1][2]["reason"] == "rollback"


def test_rollback_without_a_previous_version_and_unknown_version(tmp_path) -> None:  # type: ignore[no-untyped-def]
    m = manager(tmp_path / "r.json")
    with pytest.raises(Exception):
        m.rollback()
    with pytest.raises(ValueError):
        m.activate("9.9.9")


def test_version_survives_a_restart_but_not_a_new_container(tmp_path) -> None:  # type: ignore[no-untyped-def]
    path = tmp_path / "r.json"
    manager(path).activate("1.5.0")
    assert manager(path).current == "1.5.0"  # same file: a `docker restart` does not undo the deploy
    path.unlink()  # a re-created container starts from the image: the file is gone
    assert manager(path).current == "1.4.0"


def test_corrupt_state_file_falls_back_to_the_default(tmp_path) -> None:  # type: ignore[no-untyped-def]
    path = tmp_path / "r.json"
    path.write_text("{not json", encoding="utf-8")
    assert manager(path).current == "1.4.0"


def test_release_metric_marks_the_active_version(tmp_path) -> None:  # type: ignore[no-untyped-def]
    m = ReleaseManager("metricsvc", _Logger(), str(tmp_path / "r.json"), versions=["1.4.0", "1.5.0"], default="1.4.0")
    m.activate("1.5.0")
    assert REGISTRY.get_sample_value("app_release_info", {"service": "metricsvc", "version": "1.5.0"}) == 1.0
    assert REGISTRY.get_sample_value("app_release_info", {"service": "metricsvc", "version": "1.4.0"}) == 0.0


# --- the HTTP surface and the bad deploy in order-service --------------------------------------------------------


class _Inventory:
    """Stands in for the inventory service: strict like the real one (an unknown field is a 422)."""

    def __init__(self) -> None:
        self.bodies: list[dict] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        self.bodies.append(body)
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if set(body) - {"sku", "quantity"}:
            return httpx.Response(422, json={"detail": "extra fields not permitted"})
        return httpx.Response(200, json={"reserved": 1})


@pytest.fixture
def order(fresh):  # type: ignore[no-untyped-def]
    module = load_service("order-service", "order_app_under_test")
    fresh(module)
    inventory = _Inventory()
    with TestClient(module.app) as client:
        fresh(module)  # (the lifespan of the client may have logged; the state is reset again to be sure)
        module.app.state.http = httpx.AsyncClient(transport=httpx.MockTransport(inventory.handler))
        client.inventory = inventory  # type: ignore[attr-defined]
        client.module = module  # type: ignore[attr-defined]
        yield client


def test_release_endpoints_over_http(order) -> None:  # type: ignore[no-untyped-def]
    assert order.get("/release").json()["current"] == "1.4.0"
    assert order.post("/release", json={"version": "1.5.0"}).json()["current"] == "1.5.0"
    assert order.post("/release", json={"version": "6.6.6"}).status_code == 422
    assert order.post("/release/rollback").json()["current"] == "1.4.0"
    assert order.post("/release/rollback").json()["current"] == "1.5.0"  # a rollback is a switch to the previous one, whatever it is


def test_good_release_creates_orders(order) -> None:  # type: ignore[no-untyped-def]
    assert order.post("/orders", json={"sku": "demo-sku", "quantity": 1}).status_code == 201


def test_bad_release_fails_checkout_but_not_health(order) -> None:  # type: ignore[no-untyped-def]
    order.post("/release", json={"version": "1.5.0"})
    assert order.get("/health").status_code == 200  # a real bad deploy looks healthy
    resp = order.post("/orders", json={"sku": "demo-sku", "quantity": 1})
    assert resp.status_code == 500
    assert order.inventory.bodies[-1] == {"sku": "demo-sku", "qty": 1}  # the defect: a renamed field
    errors = [r for r in order.module.logger.records(50) if r["event"] == "bad_upstream_request"]
    assert errors and errors[-1]["upstream_status"] == 422 and errors[-1]["release"] == "1.5.0"
    assert any(r["event"] == "release_activated" and r["level"] == "WARNING" for r in order.module.logger.records(50))


def test_rollback_repairs_the_bad_release_and_a_restart_would_not(order, tmp_path) -> None:  # type: ignore[no-untyped-def]
    order.post("/release", json={"version": "1.5.0"})
    state = order.module.app.state.release
    assert type(state)(  # a new process reading the same state file = what `docker restart` does
        "order", order.module.logger, state._path, versions=state.versions
    ).current == "1.5.0"
    order.post("/release/rollback")
    assert order.post("/orders", json={"sku": "demo-sku", "quantity": 1}).status_code == 201


# --- memory leak ------------------------------------------------------------------------------------------------


def test_memory_leak_keeps_data_and_is_cleared_by_a_new_process(order) -> None:  # type: ignore[no-untyped-def]
    order.post("/chaos", json={"leak_per_request": 64})
    for _ in range(3):
        order.post("/orders", json={"sku": "demo-sku", "quantity": 1})
    assert sum(len(x) for x in order.module.app.state.leaked) == 3 * 64 * 1024
    order.delete("/chaos")  # switching the trigger off does NOT give the memory back
    assert sum(len(x) for x in order.module.app.state.leaked) == 3 * 64 * 1024
    order.post("/orders", json={"sku": "demo-sku", "quantity": 1})
    assert len(order.module.app.state.leaked) == 3


def test_memory_pressure_slows_requests_down(order, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    module = order.module
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(module, "memory_limit_bytes", lambda: 100.0)
    monkeypatch.setattr(module, "memory_usage_bytes", lambda: 40.0)
    module.app.state.leaked.append(b"x")
    asyncio.run(module._leak_and_slow("r"))
    assert slept == []  # below the pressure threshold: no delay
    monkeypatch.setattr(module, "memory_usage_bytes", lambda: 100.0)
    asyncio.run(module._leak_and_slow("r"))
    assert slept == [pytest.approx(module.LEAK_MAX_DELAY_MS / 1000)]


# --- connection pool leak (inventory) ---------------------------------------------------------------------------


class _FakeConn:
    pass


class _FakePool:
    """Behaves like redis' BlockingConnectionPool: a fixed number of connections; a full pool refuses after waiting."""

    def __init__(self, size: int) -> None:
        self.size = size
        self._in_use_connections: set[_FakeConn] = set()

    async def get_connection(self, command_name: str = "", *keys, **options):  # type: ignore[no-untyped-def]
        if len(self._in_use_connections) >= self.size:
            raise RedisConnectionError("No connection available.")
        conn = _FakeConn()
        self._in_use_connections.add(conn)
        return conn


class _FakeRedis:
    """Uses one pool connection per command, like the real client, and gives it back (so only leaked ones stay in use)."""

    def __init__(self, pool: _FakePool) -> None:
        self.pool = pool

    async def _command(self, result):  # type: ignore[no-untyped-def]
        conn = await self.pool.get_connection()
        self.pool._in_use_connections.discard(conn)
        return result

    async def get(self, key):  # type: ignore[no-untyped-def]
        return await self._command(b"1000")

    async def set(self, key, value):  # type: ignore[no-untyped-def]
        return await self._command(True)

    async def decrby(self, key, n):  # type: ignore[no-untyped-def]
        return await self._command(900)

    async def incrby(self, key, n):  # type: ignore[no-untyped-def]
        return await self._command(1000)

    async def ping(self):  # type: ignore[no-untyped-def]
        return True

    async def aclose(self) -> None:
        return None


@pytest.fixture
def inventory(fresh):  # type: ignore[no-untyped-def]
    module = load_service("inventory-service", "inventory_app_under_test")
    with TestClient(module.app) as client:
        fresh(module)
        pool = _FakePool(module.POOL_MAX)
        module.app.state.pool = pool
        module.app.state.redis = _FakeRedis(pool)
        module.app.state.health_redis = _FakeRedis(_FakePool(2))
        module.app.state.leaked = []
        client.module, client.pool = module, pool  # type: ignore[attr-defined]
        yield client


def test_pool_is_bounded_and_metrics_report_it(inventory) -> None:  # type: ignore[no-untyped-def]
    module = inventory.module
    assert module.POOL_MAX == 10
    assert REGISTRY.get_sample_value("db_pool_max", {"service": module.SERVICE}) == 10.0
    assert REGISTRY.get_sample_value("db_pool_in_use", {"service": module.SERVICE}) == 0.0


def test_leak_fills_the_pool_then_requests_fail_with_503_while_redis_stays_healthy(inventory) -> None:  # type: ignore[no-untyped-def]
    module = inventory.module
    inventory.post("/chaos", json={"leak_per_request": 1})
    statuses = [inventory.post("/reserve", json={"sku": "demo-sku", "quantity": 1}).status_code for _ in range(module.POOL_MAX + 3)]
    assert statuses[: module.POOL_MAX - 1] == [200] * (module.POOL_MAX - 1)  # the first requests work; each one keeps a connection
    assert statuses[-1] == 503
    assert REGISTRY.get_sample_value("db_pool_in_use", {"service": module.SERVICE}) == float(module.POOL_MAX)
    events = {r["event"] for r in module.logger.records(100)}
    assert "pool_exhausted" in events and "redis_error" not in events  # Redis is not blamed
    health = inventory.get("/health")
    assert health.status_code == 503 and health.json()["dependencies"] == {"redis": "up"} and health.json()["pool"] == {"in_use": module.POOL_MAX, "max": module.POOL_MAX}
    assert REGISTRY.get_sample_value("dependency_up", {"service": module.SERVICE, "dependency": "redis"}) == 1.0


def test_switching_the_leak_off_does_not_return_the_connections(inventory) -> None:  # type: ignore[no-untyped-def]
    module = inventory.module
    inventory.post("/chaos", json={"leak_per_request": 1})
    for _ in range(module.POOL_MAX + 2):
        inventory.post("/reserve", json={"sku": "demo-sku", "quantity": 1})
    inventory.delete("/chaos")  # what the executor's rollback_config does
    assert inventory.get("/chaos").json()["leak_per_request"] == 0
    assert inventory.post("/reserve", json={"sku": "demo-sku", "quantity": 1}).status_code == 503  # still exhausted
    assert inventory.get("/health").status_code == 503
    # only a new process (restart) has a new, empty pool
    inventory.module.app.state.pool = _FakePool(module.POOL_MAX)
    inventory.module.app.state.redis = _FakeRedis(inventory.module.app.state.pool)
    assert inventory.post("/reserve", json={"sku": "demo-sku", "quantity": 1}).status_code == 200


def test_inventory_rejects_unknown_fields_with_422(inventory) -> None:  # type: ignore[no-untyped-def]
    assert inventory.post("/reserve", json={"sku": "demo-sku", "qty": 1}).status_code == 422
