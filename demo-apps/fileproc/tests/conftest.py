r"""Test setup for the file-processing demo app (run separately from the backend tests).

    backend\.venv\Scripts\python.exe -m pytest demo-apps/fileproc/tests
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

APP_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(APP_ROOT))


class FakeRedis:
    """The few Redis commands the file-processing components use, kept in memory."""

    def __init__(self) -> None:
        self.hashes: dict[str, dict[str, str]] = {}
        self.lists: dict[str, list[str]] = {}
        self.keys: dict[str, str] = {}
        self.down = False
        self.status_on_push: str | None = None  # behave like a worker: mark every pushed job as this

    def _check(self) -> None:
        if self.down:
            raise RedisConnectionError("Error 111 connecting to fileproc-queue:6379. Connection refused.")

    async def ping(self) -> bool:
        self._check()
        return True

    async def exists(self, key: str) -> int:
        self._check()
        return int(key in self.keys)

    async def set(self, key: str, value: str, ex: int | None = None) -> bool:
        self._check()
        self.keys[key] = value
        return True

    async def hset(self, key: str, field: str | None = None, value: str | None = None, mapping: dict | None = None) -> int:
        self._check()
        record = self.hashes.setdefault(key, {})
        if field is not None:
            record[field] = str(value)
        for k, v in (mapping or {}).items():
            record[k] = str(v)
        return 1

    async def hget(self, key: str, field: str) -> bytes | None:
        self._check()
        value = self.hashes.get(key, {}).get(field)
        return value.encode() if value is not None else None

    async def hgetall(self, key: str) -> dict[bytes, bytes]:
        self._check()
        return {k.encode(): v.encode() for k, v in self.hashes.get(key, {}).items()}

    async def expire(self, key: str, seconds: int) -> bool:
        self._check()
        return True

    async def lpush(self, key: str, value: str) -> int:
        self._check()
        self.lists.setdefault(key, []).insert(0, value)
        if self.status_on_push:
            self.hashes[f"fileproc:job:{value}"]["status"] = self.status_on_push
        return len(self.lists[key])

    async def llen(self, key: str) -> int:
        self._check()
        return len(self.lists.get(key, []))

    async def lindex(self, key: str, index: int) -> bytes | None:
        self._check()
        queue = self.lists.get(key, [])
        return queue[index].encode() if queue else None

    async def brpop(self, key: str, timeout: int = 0):  # type: ignore[no-untyped-def]
        self._check()
        queue = self.lists.get(key, [])
        return (key.encode(), queue.pop().encode()) if queue else None

    async def aclose(self) -> None:
        return None


@pytest.fixture
def fake_redis() -> FakeRedis:
    return FakeRedis()
