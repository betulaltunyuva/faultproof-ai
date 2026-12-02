from __future__ import annotations

from app.llm.base import LLMError, LLMInvalidOutput, LLMProvider, parse_structured
from app.llm.gemini import GeminiProvider
from app.llm.metered import MeteredProvider
from app.llm.mock import MockProvider


def create_provider(provider: str, model: str = "", api_key: str = "", max_requests_per_minute: int | None = None) -> LLMProvider:
    """Build the provider named by ``LLM_PROVIDER``: ``mock`` or ``gemini``."""
    if provider == "mock":
        return MockProvider()
    if provider == "gemini":
        return GeminiProvider(model, api_key, max_requests_per_minute=max_requests_per_minute)
    raise LLMError(f"LLM_PROVIDER={provider!r} is not implemented (available: mock, gemini)")


__all__ = ["GeminiProvider", "MeteredProvider", "LLMError", "LLMInvalidOutput", "LLMProvider", "MockProvider", "create_provider", "parse_structured"]
