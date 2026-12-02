"""Shared checks for endpoints that change things (starting experiments, approving recoveries)."""

from __future__ import annotations

import hmac

from fastapi import HTTPException, Request

LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost"}
DEFAULT_ORIGINS = ("http://localhost:5173", "http://127.0.0.1:5173")


def check_origin(request: Request) -> None:
    """A web page from another site must not be able to make the user's browser start a fault or approve a recovery.

    Browsers always send ``Origin`` on cross-site POSTs; scripts and curl do not send it. If it is present it must be
    one of the dashboard's own origins.
    """
    origin = request.headers.get("origin")
    allowed = getattr(request.app.state, "allowed_origins", DEFAULT_ORIGINS)
    if origin is not None and origin not in allowed:
        raise HTTPException(status_code=403, detail="requests from this origin are not allowed")


def check_token_or_local(request: Request, token: str | None, header: str, what: str) -> None:
    """With a configured token it is always required; without one only the local machine is trusted."""
    check_origin(request)
    if token:
        if not hmac.compare_digest(request.headers.get(header, "").encode(), token.encode()):
            raise HTTPException(status_code=403, detail=f"missing or wrong {header}")
        return
    host = request.client.host if request.client else ""
    if host not in LOCAL_HOSTS:
        raise HTTPException(status_code=403, detail=f"{what} only accepts requests from the local machine (or a configured token)")
