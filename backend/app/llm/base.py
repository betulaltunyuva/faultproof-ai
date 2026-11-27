"""Provider-independent LLM interface. Every call returns a validated Pydantic object or raises."""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

T = TypeVar("T", bound=BaseModel)


class LLMError(RuntimeError):
    """The provider could not produce an answer (configuration, network, quota...)."""


class LLMInvalidOutput(LLMError):
    """The provider answered, but not with JSON that matches the expected schema."""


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

    @abstractmethod
    async def complete(self, task: str, instructions: str, payload: dict[str, Any]) -> str:
        """Return the model's raw text answer (expected to be a JSON object)."""

    async def generate_structured(
        self, task: str, instructions: str, payload: dict[str, Any], response_model: type[T]
    ) -> T:
        return parse_structured(await self.complete(task, instructions, payload), response_model)
