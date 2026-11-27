"""Backend launcher used by ``phase4_completion_test.py``.

Starts the normal application but can force the *Planning* step to answer with a fixed option
(``PHASE4_FORCED_PLANS`` = JSON list, one entry per Planning call; ``null`` = use the real/mock model).
That is how the test reproduces "Planning proposed something unsuitable" deterministically, even
when the real LLM is in use. Diagnosis is never touched. Production code is not changed by this.

    uvicorn --factory phase4_backend:create --app-dir scripts   (run from backend/, with PYTHONPATH=.)
"""

from __future__ import annotations

import json
import os
from typing import Any

from app.config.settings import get_settings
from app.llm import LLMProvider, create_provider
from app.main import create_app


class ForcedPlanning(LLMProvider):
    name = "forced-planning"

    def __init__(self, inner: LLMProvider, plans: list[dict[str, Any] | None]) -> None:
        self._inner = inner
        self._plans = plans

    async def complete(self, task: str, instructions: str, payload: dict[str, Any]) -> str:
        if task == "planning" and self._plans:
            forced = self._plans.pop(0)
            if forced is not None:
                return json.dumps({"options": [{**forced, "rationale": "forced by the phase 4 completion test"}]})
        return await self._inner.complete(task, instructions, payload)


def create():  # type: ignore[no-untyped-def]
    settings = get_settings()
    provider = create_provider(settings.llm_provider, settings.llm_model, settings.llm_api_key)
    plans = json.loads(os.getenv("PHASE4_FORCED_PLANS") or "[]")
    return create_app(start_monitoring=True, llm=ForcedPlanning(provider, plans) if plans else provider)
