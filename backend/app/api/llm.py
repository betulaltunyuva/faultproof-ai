"""Dashboard view of the language model's health. Read-only; never shows keys."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

router = APIRouter(prefix="/llm")


@router.get("/status")
async def llm_status(request: Request) -> dict[str, Any]:
    llm = getattr(request.app.state, "llm", None)
    if llm is None:
        return {
            "state": "not_configured",
            "message": "This backend is not running the agents, so no model is in use.",
            "is_live_model": False,
        }
    return llm.status()
