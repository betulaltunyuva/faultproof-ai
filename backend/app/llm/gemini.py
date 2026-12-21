"""Google Gemini provider (REST API through httpx; no extra SDK).

The API key is sent in a request header and is never put in URLs, logs or error messages (every message is scrubbed).
Failures are told apart, because they need different reactions:

* 429 with a *per-minute* limit: retried with exponential backoff (the server's own hint wins, capped);
* 503 (the model is overloaded): retried once after a longer wait. If it is still overloaded (or the call times out), no
  request at all is sent for a cooldown that doubles while the overload lasts (60 s, 120 s, ... up to 10 min). A call that
  arrives during a short cooldown (up to 90 s) waits it out and then tries once, instead of failing at once. On the free
  tier the refused attempts evidently count against the small daily quota too: on 2026-12-14/15, five
  retries per call during a "high demand" outage used up the whole day's quota in about ten minutes;
* 429 with a *daily* quota: never retried; afterwards no request is sent at all until the quota is due to reset;
* timeouts and connection errors: retried a couple of times, then reported as such;
* 401/403/404: the key or model is wrong, retrying is pointless;
* a client-side rate limiter keeps the request rate below the configured per-minute budget.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from app.llm.base import (
    LLMAuthError,
    LLMConnectionError,
    LLMError,
    LLMProvider,
    LLMQuotaExhausted,
    LLMRateLimited,
    LLMTimeout,
    LLMUnavailable,
)

log = logging.getLogger("faultproof.llm")

BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
RETRYABLE_STATUS = frozenset({429})  # rate limits; an overload (503) has its own, smaller budget
OVERLOAD_STATUS = 503
_RETRY_DELAY = re.compile(r"(\d+(?:\.\d+)?)s")
_KEY_SHAPE = re.compile(r"AIza[0-9A-Za-z_\-]{20,}")
DEFAULT_QUOTA_COOLDOWN_S = 3600.0
MAX_QUOTA_COOLDOWN_S = 24 * 3600.0


class GeminiProvider(LLMProvider):
    name = "gemini"

    def __init__(
        self,
        model: str,
        api_key: str,
        *,
        timeout_s: float = 120.0,  # gemini-3.x on the free tier often needs more than 60 s under load
        max_retries: int = 4,
        max_network_retries: int = 2,
        max_overload_retries: int = 1,
        overload_delay_s: float = 20.0,
        overload_cooldown_s: float = 60.0,
        max_overload_cooldown_s: float = 600.0,
        max_overload_wait_s: float = 90.0,
        base_delay_s: float = 3.0,
        max_delay_s: float = 30.0,
        max_requests_per_minute: int | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not model:
            raise LLMError("LLM_MODEL is empty; set it for the gemini provider")
        if not api_key:
            raise LLMError("LLM_API_KEY is empty; set it in .env for the gemini provider")
        self._model = model
        self._api_key = api_key
        self._client = httpx.AsyncClient(timeout=timeout_s, transport=transport)
        self._max_retries = max_retries
        self._max_network_retries = max_network_retries
        self._max_overload_retries = max_overload_retries
        self._overload_delay_s = overload_delay_s
        self._overload_cooldown_s = overload_cooldown_s
        self._max_overload_cooldown_s = max_overload_cooldown_s
        self._max_overload_wait_s = max_overload_wait_s
        self._overload_until: float | None = None
        self._overload_streak = 0
        self._base_delay_s = base_delay_s
        self._max_delay_s = max_delay_s
        self._sleep = sleep
        self._clock = clock
        self._rpm = max_requests_per_minute
        self._sent: deque[float] = deque()
        self._quota_until: float | None = None
        self.counters = {"http_requests": 0, "retries": 0, "throttled_waits": 0, "quota_blocked": 0, "overload_blocked": 0, "overload_waits": 0}

    def __repr__(self) -> str:  # never expose the key
        return f"GeminiProvider(model={self._model!r})"

    async def aclose(self) -> None:
        await self._client.aclose()

    # --- helpers -----------------------------------------------------------------------------

    def _clean(self, text: object) -> str:
        """Remove the API key (and anything shaped like one) from text that may reach logs, errors or the dashboard."""
        out = str(text).replace(self._api_key, "[redacted-key]")
        return _KEY_SHAPE.sub("[redacted-key]", out)

    def quota_remaining_s(self) -> float | None:
        if self._quota_until is None:
            return None
        left = self._quota_until - self._clock()
        if left <= 0:
            self._quota_until = None
            return None
        return left

    def overload_remaining_s(self) -> float | None:
        if self._overload_until is None:
            return None
        left = self._overload_until - self._clock()
        if left <= 0:
            self._overload_until = None
            return None
        return left

    def _overloaded(self) -> None:
        """The model stayed overloaded (or did not answer in time) for a whole call: pause before the next request."""
        self._overload_streak += 1
        cooldown = min(self._overload_cooldown_s * (2 ** (self._overload_streak - 1)), self._max_overload_cooldown_s)
        self._overload_until = self._clock() + cooldown

    def diagnostics(self) -> dict[str, Any]:
        return {**self.counters, "quota_remaining_s": self.quota_remaining_s(), "overload_remaining_s": self.overload_remaining_s(),
                "max_requests_per_minute": self._rpm}

    async def _throttle(self) -> None:
        """Client-side rate limit: never more than ``max_requests_per_minute`` requests in any 60 s window."""
        if not self._rpm:
            return
        while True:
            now = self._clock()
            while self._sent and now - self._sent[0] >= 60.0:
                self._sent.popleft()
            if len(self._sent) < self._rpm:
                self._sent.append(now)
                return
            wait = 60.0 - (now - self._sent[0])
            self.counters["throttled_waits"] += 1
            await self._sleep(max(wait, 0.05))

    # --- the call ----------------------------------------------------------------------------

    async def complete(self, task: str, instructions: str, payload: dict[str, Any]) -> str:
        remaining = self.quota_remaining_s()
        if remaining is not None:
            self.counters["quota_blocked"] += 1
            err = LLMQuotaExhausted(f"gemini daily quota exhausted earlier; no request sent (resets in about {remaining:.0f}s)")
            err.retry_after_s = remaining
            raise err
        pause = self.overload_remaining_s()
        if pause is not None and pause <= self._max_overload_wait_s:
            # A short pause: waiting costs no request, while failing now would make the caller repeat its whole analysis.
            self.counters["overload_waits"] += 1
            log.warning("gemini was overloaded on the last call; waiting %.0fs before the next request", pause)
            await self._sleep(pause)
            # the pause is over: a timer that wakes a few milliseconds early must not refuse the request it waited for
            self._overload_until, pause = None, None
        if pause is not None:
            self.counters["overload_blocked"] += 1
            err = LLMUnavailable(f"gemini was overloaded on the last call; no request sent for about {pause:.0f}s more")
            err.retry_after_s = pause
            raise err

        body = {
            "systemInstruction": {"parts": [{"text": instructions}]},
            "contents": [{"role": "user", "parts": [{"text": json.dumps(payload, ensure_ascii=False)}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
        }
        url = f"{BASE_URL}/models/{self._model}:generateContent"
        headers = {"x-goog-api-key": self._api_key, "content-type": "application/json"}

        status_attempt = 0
        network_attempt = 0
        overload_attempt = 0
        while True:
            await self._throttle()
            self.counters["http_requests"] += 1
            try:
                resp = await self._client.post(url, json=body, headers=headers)
            except httpx.TimeoutException as exc:
                if network_attempt < self._max_network_retries:
                    delay = self._backoff(network_attempt)
                    network_attempt += 1
                    self.counters["retries"] += 1
                    log.warning("gemini timed out; retrying in %.0fs (%d/%d)", delay, network_attempt, self._max_network_retries)
                    await self._sleep(delay)
                    continue
                self._overloaded()
                raise LLMTimeout(f"gemini request timed out ({type(exc).__name__})") from exc
            except httpx.HTTPError as exc:
                if network_attempt < self._max_network_retries:
                    delay = self._backoff(network_attempt)
                    network_attempt += 1
                    self.counters["retries"] += 1
                    log.warning("gemini unreachable (%s); retrying in %.0fs", type(exc).__name__, delay)
                    await self._sleep(delay)
                    continue
                raise LLMConnectionError(f"gemini request failed: {type(exc).__name__}") from exc

            if resp.status_code == 429 and self._daily_quota_exhausted(resp):
                # Waiting a few seconds cannot help: the free tier allows a fixed number of requests per day.
                hint = self._server_delay_hint(resp)
                cooldown = min(hint if hint else DEFAULT_QUOTA_COOLDOWN_S, MAX_QUOTA_COOLDOWN_S)
                self._quota_until = self._clock() + cooldown
                err = LLMQuotaExhausted(
                    f"gemini daily quota exhausted ({self._clean(self._error_message(resp))[:160]}); "
                    f"resets in about {hint or 0:.0f}s"
                )
                err.retry_after_s = cooldown
                raise err
            if resp.status_code in RETRYABLE_STATUS and status_attempt < self._max_retries:
                delay = self._retry_delay(resp, status_attempt)
                status_attempt += 1
                self.counters["retries"] += 1
                log.warning("gemini busy (HTTP %d); retrying in %.0fs (%d/%d)", resp.status_code, delay, status_attempt, self._max_retries)
                await self._sleep(delay)
                continue
            if resp.status_code == OVERLOAD_STATUS:
                if overload_attempt < self._max_overload_retries:
                    hint = self._server_delay_hint(resp)
                    delay = min(max(hint if hint is not None else self._overload_delay_s * (2**overload_attempt), 1.0), self._max_delay_s)
                    overload_attempt += 1
                    self.counters["retries"] += 1
                    log.warning("gemini overloaded (HTTP 503); retrying in %.0fs (%d/%d)", delay, overload_attempt, self._max_overload_retries)
                    await self._sleep(delay)
                    continue
                self._overloaded()
            if resp.status_code != 200:
                raise self._http_error(resp)
            self._overload_streak = 0
            return self._extract_text(resp)

    def _http_error(self, resp: httpx.Response) -> LLMError:
        message = f"gemini returned HTTP {resp.status_code}: {self._clean(self._error_message(resp))}"
        if resp.status_code == 429:
            err: LLMError = LLMRateLimited(message)
            err.retry_after_s = self._server_delay_hint(resp)
            return err
        if resp.status_code >= 500:
            return LLMUnavailable(message)
        if resp.status_code in (401, 403, 404):
            return LLMAuthError(message)
        return LLMError(message)

    def _backoff(self, attempt: int) -> float:
        return min(max(self._base_delay_s * (2**attempt), 1.0), self._max_delay_s)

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

    def _extract_text(self, resp: httpx.Response) -> str:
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
