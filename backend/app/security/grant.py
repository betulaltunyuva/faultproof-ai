"""Signed, short-lived grants for exactly one recovery action.

The recovery executor does not trust a request because it reached its port. It carries out an action only with a grant that the
backend signs (HMAC-SHA256) AFTER the ActionGate has let the action through (Safety approval, and a matching human approval when the
risk needs one). A grant names the incident, the action id, the action and the target, and expires after ``ttl_s`` seconds; the
executor checks all of them, and its atomic action-id reservation makes a grant usable once. A direct HTTP call that skipped the
control chain has no grant and is refused.

The key is shared by the backend and the executor on the same machine: ``FAULTPROOF_EXECUTOR_KEY`` if set (at least 32 characters),
otherwise the file named by ``FAULTPROOF_EXECUTOR_KEY_FILE`` (default ``<repo>/.executor_key``, created on first use, git-ignored).
The executor has its own copy of the verification side (``recovery-executor/executor/grant.py``); it does not import the backend.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import uuid
from pathlib import Path
from typing import Callable

GRANT_HEADER = "X-FaultProof-Grant"
DEFAULT_TTL_S = 60
KEY_ENV = "FAULTPROOF_EXECUTOR_KEY"
KEY_FILE_ENV = "FAULTPROOF_EXECUTOR_KEY_FILE"
MIN_KEY_LEN = 32


class GrantKeyError(RuntimeError):
    """No usable signing key."""


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def load_or_create_key(default_file: Path) -> bytes:
    """The shared key: the environment variable, else the key file (created atomically if missing, so two processes agree)."""
    value = os.getenv(KEY_ENV)
    if value:
        if len(value) < MIN_KEY_LEN:
            raise GrantKeyError(f"{KEY_ENV} must be at least {MIN_KEY_LEN} characters")
        return value.encode("utf-8")
    path = Path(os.getenv(KEY_FILE_ENV) or default_file)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
        tmp.write_text(secrets.token_hex(32), encoding="ascii")
        try:
            os.link(tmp, path)  # atomic and never overwrites: if another process was first, its key wins
        except FileExistsError:
            pass
        finally:
            tmp.unlink(missing_ok=True)
    key = path.read_text(encoding="ascii").strip()
    if len(key) < MIN_KEY_LEN:
        raise GrantKeyError(f"the key file {path} is shorter than {MIN_KEY_LEN} characters")
    return key.encode("ascii")


def new_action_id() -> str:
    return f"ACT-{uuid.uuid4().hex[:16]}"


class GrantSigner:
    def __init__(self, key: bytes, ttl_s: int = DEFAULT_TTL_S, clock: Callable[[], float] = time.time) -> None:
        if len(key) < MIN_KEY_LEN:
            raise GrantKeyError(f"the signing key must be at least {MIN_KEY_LEN} bytes")
        self._key = key
        self._ttl_s = ttl_s
        self._clock = clock

    @classmethod
    def from_environment(cls, repo_root: Path) -> GrantSigner:
        return cls(load_or_create_key(repo_root / ".executor_key"))

    def sign(self, *, action: str, target: str | None, incident_id: str, action_id: str) -> str:
        payload = {"v": 1, "inc": incident_id, "aid": action_id, "act": action, "tgt": target, "exp": int(self._clock()) + self._ttl_s}
        body = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        mac = hmac.new(self._key, body, hashlib.sha256).digest()
        return f"v1.{_b64(body)}.{_b64(mac)}"
