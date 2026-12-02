"""Provider-independent LLM interface. Every call returns a validated Pydantic object or raises."""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

T = TypeVar("T", bound=BaseModel)


class LLMError(RuntimeError):
    """The provider could not produce an answer (configuration, network, quota...).

    The subclasses say *why*, so callers (and the dashboard) can tell a busy model from an exhausted
    quota from a network problem. ``kind`` is a stable label used in metrics.
    """

    kind = "error"
    retry_after_s: float | None = None


class LLMRateLimited(LLMError):
    """HTTP 429 that is not the daily quota: too many requests per minute."""

    kind = "rate_limited"


class LLMQuotaExhausted(LLMError):
    """The daily request quota is used up; waiting a few seconds cannot help."""

    kind = "quota_exhausted"


class LLMUnavailable(LLMError):
    """HTTP 5xx / overloaded model."""

    kind = "unavailable"


class LLMTimeout(LLMError):
    kind = "timeout"


class LLMConnectionError(LLMError):
    kind = "connection"


class LLMAuthError(LLMError):
    """The key was refused (HTTP 401/403) or the model name is unknown (404): retrying cannot fix it."""

    kind = "auth"


class LLMInvalidOutput(LLMError):
    """The provider answered, but not with JSON that matches the expected schema."""

    kind = "invalid_output"


_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL)


def parse_structured(raw: str, response_model: type[T]) -> T:
    """Parse model text as JSON and validate it. Invalid or incomplete output never gets through."""
    text = raw.strip()
    fenced = _FENCE.match(text)
    if fenced:
        text = fenced.group(1)
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LLMInvalidOutput(f"output is not valid JSON: {exc}") from exc
    try:
        return response_model.model_validate(data)
    except ValidationError as exc:
        raise LLMInvalidOutput(f"output does not match {response_model.__name__}: {exc}") from exc


class LLMProvider(ABC):
    name: str
    is_live: bool = True  # False for stand-ins (the mock): their answers must never be shown as a live model's

    @abstractmethod
    async def complete(self, task: str, instructions: str, payload: dict[str, Any]) -> str:
        """Return the model's raw text answer (expected to be a JSON object)."""

    async def generate_structured(
        self, task: str, instructions: str, payload: dict[str, Any], response_model: type[T]
    ) -> T:
        return parse_structured(await self.complete(task, instructions, payload), response_model)
