"""Pieces shared by the LLM-backed agents."""

from __future__ import annotations

from typing import Any


class AgentRunError(Exception):
    """An agent run failed. Carries what is needed to record the failed attempt."""

    def __init__(self, status: str, message: str, input_summary: dict[str, Any], retryable: bool = True) -> None:
        super().__init__(message)
        self.status = status  # "invalid_output" | "error"
        self.message = message
        self.input_summary = input_summary
        # False: asking again at once cannot give a different answer (e.g. nothing could be measured at all), so no further attempt is made
        self.retryable = retryable
