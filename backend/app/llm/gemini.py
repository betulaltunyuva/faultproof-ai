"""Google Gemini provider (REST API through httpx; no extra SDK).

The API key is sent in a request header and is never put in URLs, logs or error messages.
Rate limiting (HTTP 429, common on the free tier) and temporary overload (HTTP 503) are retried a few
times after a short wait.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from app.llm.base import LLMError, LLMProvider

log = logging.getLogger("faultproof.llm")

BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
RETRYABLE_STATUS = frozenset({429, 503})
_RETRY_DELAY = re.compile(r"(\d+(?:\.\d+)?)s")


class GeminiProvider(LLMProvider):
    name = "gemini"

    def __init__(
        self,
        model: str,
        api_key: str,
        *,
        timeout_s: float = 120.0,  # gemini-3.x on the free tier often needs more than 60 s under load
        max_retries: int = 4,
        base_delay_s: float = 3.0,
        max_delay_s: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if not model:
            raise LLMError("LLM_MODEL is empty; set it for the gemini provider")
        if not api_key:
            raise LLMError("LLM_API_KEY is empty; set it in .env for the gemini provider")
        self._model = model
        self._api_key = api_key
        self._client = httpx.AsyncClient(timeout=timeout_s, transport=transport)
        self._max_retries = max_retries
        self._base_delay_s = base_delay_s
        self._max_delay_s = max_delay_s
        self._sleep = sleep

    def __repr__(self) -> str:  # never expose the key
        return f"GeminiProvider(model={self._model!r})"

    async def aclose(self) -> None:
        await self._client.aclose()

    async def complete(self, task: str, instructions: str, payload: dict[str, Any]) -> str:
        body = {
            "systemInstruction": {"parts": [{"text": instructions}]},
            "contents": [{"role": "user", "parts": [{"text": json.dumps(payload, ensure_ascii=False)}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
        }
        url = f"{BASE_URL}/models/{self._model}:generateContent"
        headers = {"x-goog-api-key": self._api_key, "content-type": "application/json"}

        for attempt in range(self._max_retries + 1):
            try:
                resp = await self._client.post(url, json=body, headers=headers)
            except httpx.HTTPError as exc:
                raise LLMError(f"gemini request failed: {type(exc).__name__}") from exc

            if resp.status_code == 429 and self._daily_quota_exhausted(resp):
                # Waiting a few seconds cannot help: the free tier allows a fixed number of requests per day.
                raise LLMError(
                    f"gemini daily quota exhausted ({self._error_message(resp)[:160]}); "
                    f"resets in about {self._server_delay_hint(resp) or 0:.0f}s"
                )
            if resp.status_code in RETRYABLE_STATUS and attempt < self._max_retries:
                delay = self._retry_delay(resp, attempt)
                log.warning("gemini busy (HTTP %d); retrying in %.0fs (%d/%d)", resp.status_code, delay, attempt + 1, self._max_retries)
                await self._sleep(delay)
                continue
            if resp.status_code != 200:
                raise LLMError(f"gemini returned HTTP {resp.status_code}: {self._error_message(resp)}")
            return self._extract_text(resp)
        raise LLMError("gemini retries exhausted")  # pragma: no cover - loop always returns or raises

    @staticmethod
    def _server_delay_hint(resp: httpx.Response) -> float | None:
        """The server's own suggestion (Retry-After header or RetryInfo in the body), in seconds."""
        header = resp.headers.get("retry-after")
        if header and header.replace(".", "", 1).isdigit():
            return float(header)
        try:
            for detail in resp.json()["error"].get("details", []):
                if "retryDelay" in detail and (m := _RETRY_DELAY.fullmatch(str(detail["retryDelay"]))):
                    return float(m.group(1))
        except (ValueError, KeyError, AttributeError, TypeError):
            pass
        return None

    @staticmethod
    def _daily_quota_exhausted(resp: httpx.Response) -> bool:
        try:
            for detail in resp.json()["error"].get("details", []):
                for violation in detail.get("violations", []):
                    if "PerDay" in str(violation.get("quotaId", "")):
                        return True
        except (ValueError, KeyError, AttributeError, TypeError):
            pass
        return False

    def _retry_delay(self, resp: httpx.Response, attempt: int) -> float:
        """Server hint if there is one, else exponential backoff; never longer than ``max_delay_s``."""
        hint = self._server_delay_hint(resp)
        delay = hint if hint is not None else self._base_delay_s * (2**attempt)
        return min(max(delay, 1.0), self._max_delay_s)

    @staticmethod
    def _error_message(resp: httpx.Response) -> str:
        try:
            return str(resp.json()["error"]["message"])[:300]
        except (ValueError, KeyError, TypeError):
            return "no error message"

    @staticmethod
    def _extract_text(resp: httpx.Response) -> str:
        try:
            data = resp.json()
            candidate = data["candidates"][0]
            parts = candidate["content"]["parts"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            reason = ""
            try:
                reason = f" (finishReason={resp.json()['candidates'][0].get('finishReason')})"
            except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                pass
            raise LLMError(f"gemini returned no usable answer{reason}") from exc
        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
        if not text.strip():
            raise LLMError("gemini returned an empty answer")
        return text
