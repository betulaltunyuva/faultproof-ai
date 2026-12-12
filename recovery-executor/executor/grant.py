"""Verification of the backend's signed action grants (the signing side is ``backend/app/security/grant.py``).

A request is carried out only if it carries a grant that
* is signed with the shared key (HMAC-SHA256, compared in constant time),
* has not expired and does not claim to live longer than ``MAX_TTL_S``,
* names exactly this request's incident, action id, action and target.
Using a grant twice is stopped by the audit log's atomic action-id reservation, not here.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import os
import secrets
import time
import uuid
from pathlib import Path
from typing import Callable

from executor.models import ActionRequest

GRANT_HEADER = "X-FaultProof-Grant"
KEY_ENV = "FAULTPROOF_EXECUTOR_KEY"
KEY_FILE_ENV = "FAULTPROOF_EXECUTOR_KEY_FILE"
MIN_KEY_LEN = 32
MAX_TTL_S = 300  # a grant claiming a longer life is refused even if it is correctly signed


class GrantKeyError(RuntimeError):
    """No usable verification key."""


def load_or_create_key(default_file: Path) -> bytes:
    """Same rules as the backend: the environment variable, else the shared key file (created atomically if missing)."""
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
            os.link(tmp, path)
        except FileExistsError:
            pass
        finally:
            tmp.unlink(missing_ok=True)
    key = path.read_text(encoding="ascii").strip()
    if len(key) < MIN_KEY_LEN:
        raise GrantKeyError(f"the key file {path} is shorter than {MIN_KEY_LEN} characters")
    return key.encode("ascii")


def _unb64(text: str) -> bytes:
    return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)  # strict: stray characters are an error


class GrantVerifier:
    def __init__(self, key: bytes, clock: Callable[[], float] = time.time) -> None:
        if len(key) < MIN_KEY_LEN:
            raise GrantKeyError(f"the verification key must be at least {MIN_KEY_LEN} bytes")
        self._key = key
        self._clock = clock

    def check(self, token: str | None, request: ActionRequest) -> str | None:
        """None if the grant authorises exactly this request, otherwise the reason it does not."""
        if not token:
            return "no grant: the executor only acts on actions the backend authorised (Safety, approval, action gate)"
        if not request.action_id:
            return "a granted action needs an action id"
        parts = token.split(".")
        if len(parts) != 3 or parts[0] != "v1":
            return "malformed grant"
        try:
            body, mac = _unb64(parts[1]), _unb64(parts[2])
        except (binascii.Error, ValueError):
            return "malformed grant"
        if not hmac.compare_digest(mac, hmac.new(self._key, body, hashlib.sha256).digest()):
            return "invalid grant signature"
        try:
            payload = json.loads(body)
        except ValueError:
            return "malformed grant"
        if not isinstance(payload, dict) or payload.get("v") != 1 or not isinstance(payload.get("exp"), int):
            return "malformed grant"
        now = self._clock()
        if payload["exp"] <= now:
            return "the grant has expired"
        if payload["exp"] > now + MAX_TTL_S:
            return "the grant claims too long a life"
        wanted = {"inc": request.incident_id, "aid": request.action_id, "act": request.action, "tgt": request.target}
        for field, value in wanted.items():
            if payload.get(field) != value:
                return f"the grant was issued for another {dict(inc='incident', aid='action id', act='action', tgt='target')[field]}"
        return None
