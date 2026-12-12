"""Signed executor grants in tests: one test key, a signer (the backend side), a verifier (the executor side)."""

from __future__ import annotations

import time
from typing import Any, Callable

from fastapi.testclient import TestClient

from app.security.grant import GRANT_HEADER, GrantSigner, new_action_id
from executor.grant import GrantVerifier

TEST_KEY = b"test-only-key-for-signed-executor-grants-0123456789"


def signer(ttl_s: int = 60, clock: Callable[[], float] = time.time) -> GrantSigner:
    return GrantSigner(TEST_KEY, ttl_s=ttl_s, clock=clock)


def verifier(clock: Callable[[], float] = time.time) -> GrantVerifier:
    return GrantVerifier(TEST_KEY, clock=clock)


def grant_for(body: dict[str, Any]) -> str:
    return signer().sign(action=str(body.get("action")), target=body.get("target"), incident_id=body.get("incident_id"), action_id=body["action_id"])  # type: ignore[arg-type]


class GrantingClient(TestClient):
    """A TestClient that signs every ``POST /actions`` the way the backend's ActionGate does, so a test can check the executor's
    OWN rules (allow-list, labels, idempotency). Pass ``headers={GRANT_HEADER: ""}`` to send a request without a grant."""

    def post(self, url: str, *args: Any, **kwargs: Any):  # type: ignore[no-untyped-def, override]
        body = kwargs.get("json")
        if url == "/actions" and isinstance(body, dict):
            body = {**body}
            body.setdefault("action_id", new_action_id())
            kwargs["json"] = body
            headers = dict(kwargs.get("headers") or {})
            headers.setdefault(GRANT_HEADER, grant_for(body))
            kwargs["headers"] = headers
        return super().post(url, *args, **kwargs)
