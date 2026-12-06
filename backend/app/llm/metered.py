"""Wraps any provider: counts requests, latency, failures by kind, estimated tokens/cost, and avoids repeated identical calls.

* **Status** (``available`` / ``degraded`` / ``quota_exhausted`` / ``unavailable`` / ``mock``) is derived only from what
  really happened to recent calls. The mock is always reported as ``mock``: its answers are never presented as a live model's.
* **Cache**: a validated answer for the exact same task and payload is reused for a few minutes, so re-running an analysis of
  the same incident does not spend another request. Invalid answers are never cached (a retry must ask again).
* **Cost** is an estimate: tokens are approximated as characters / 4 and priced with ``LLM_PRICE_IN_PER_1M`` /
  ``LLM_PRICE_OUT_PER_1M`` if those are set (otherwise no cost is claimed).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from collections import Counter, OrderedDict, deque
from typing import Any

from pydantic import BaseModel

from app.llm.base import LLMError, LLMInvalidOutput, LLMProvider, LLMUnavailable, T
from app.reliability.runtime import DEPS, beat

_KEY_SHAPE = re.compile(r"AIza[0-9A-Za-z_\-]{20,}")
RECENT = 10
BREAKER_KINDS = ("timeout", "connection", "unavailable", "error")  # a quota or a refused key is not an outage: waiting a little cannot tell us anything


def _tokens(text: str) -> int:
    return max(1, len(text) // 4)


class MeteredProvider(LLMProvider):
    def __init__(
        self,
        inner: LLMProvider,
        *,
        cache_ttl_s: float = 300.0,
        cache_size: int = 64,
        price_in_per_1m: float | None = None,
        price_out_per_1m: float | None = None,
        clock=time.monotonic,  # type: ignore[no-untyped-def]
        max_concurrent: int | None = None,
    ) -> None:
        self._inner = inner
        self._sem = asyncio.Semaphore(max_concurrent) if max_concurrent else None  # model calls get their own limit, separate from recovery actions
        self.name = inner.name
        self.is_live = inner.is_live
        self._ttl, self._size, self._clock = cache_ttl_s, cache_size, clock
        self._price_in, self._price_out = price_in_per_1m, price_out_per_1m
        self._cache: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._recent: deque[tuple[bool, str]] = deque(maxlen=RECENT)
        self.calls = 0
        self.successes = 0
        self.failures: Counter[str] = Counter()
        self.cache_hits = 0
        self.latency_total_s = 0.0
        self.latency_max_s = 0.0
        self.tokens_in = 0
        self.tokens_out = 0
        self.last_error: str | None = None
        self.last_error_kind: str | None = None
        self.last_success_at: float | None = None

    def __getattr__(self, item: str) -> Any:  # delegate extras (aclose, diagnostics, ...)
        return getattr(self._inner, item)

    # --- calls -------------------------------------------------------------------------------

    async def complete(self, task: str, instructions: str, payload: dict[str, Any]) -> str:
        if self._inner.is_live and not DEPS.allow("llm"):  # the model keeps failing: no further load on it until a trial call is due; callers use their fallback
            self.failures["circuit_open"] += 1
            raise LLMUnavailable("the language-model circuit breaker is open: calls are paused after repeated failures and a trial call follows after the cooldown")
        started = self._clock()
        self.calls += 1
        self.tokens_in += _tokens(instructions + json.dumps(payload, default=str))
        beat()
        try:
            if self._sem is not None:
                async with self._sem:
                    text = await self._inner.complete(task, instructions, payload)
            else:
                text = await self._inner.complete(task, instructions, payload)
        except LLMError as exc:
            self._finish(started, False, exc.kind, str(exc))
            if exc.kind in BREAKER_KINDS and self._inner.is_live:
                DEPS.failure("llm", exc.kind)
            beat()
            raise
        except Exception as exc:  # noqa: BLE001
            self._finish(started, False, "error", repr(exc))
            if self._inner.is_live:
                DEPS.failure("llm", "error")
            raise
        self._finish(started, True, "ok", "")
        if self._inner.is_live:
            DEPS.success("llm")
        beat()
        self.tokens_out += _tokens(text)
        return text

    async def generate_structured(
        self, task: str, instructions: str, payload: dict[str, Any], response_model: type[T]
    ) -> T:
        key = hashlib.sha256(
            json.dumps([task, instructions, payload, response_model.__name__], sort_keys=True, default=str).encode()
        ).hexdigest()
        hit = self._cache.get(key)
        if hit is not None and self._clock() - hit[0] < self._ttl:
            self.cache_hits += 1
            self._cache.move_to_end(key)
            return response_model.model_validate(hit[1])
        try:
            result = await super().generate_structured(task, instructions, payload, response_model)
        except LLMInvalidOutput as exc:
            self.note_invalid_output(str(exc))
            raise
        if isinstance(result, BaseModel) and self._ttl > 0:
            self._cache[key] = (self._clock(), result.model_dump())
            while len(self._cache) > self._size:
                self._cache.popitem(last=False)
        return result

    def note_invalid_output(self, message: str) -> None:
        """The call itself worked but its answer was unusable (counted as a failure of kind invalid_output)."""
        self.failures["invalid_output"] += 1
        self.last_error, self.last_error_kind = self._scrub(message), "invalid_output"

    def _finish(self, started: float, ok: bool, kind: str, message: str) -> None:
        elapsed = max(0.0, self._clock() - started)
        self.latency_total_s += elapsed
        self.latency_max_s = max(self.latency_max_s, elapsed)
        self._recent.append((ok, kind))
        if ok:
            self.successes += 1
            self.last_success_at = time.time()
        else:
            self.failures[kind] += 1
            self.last_error, self.last_error_kind = self._scrub(message), kind

    @staticmethod
    def _scrub(message: str) -> str:
        return _KEY_SHAPE.sub("[redacted-key]", message)[:240]

    # --- status ------------------------------------------------------------------------------

    def status(self) -> dict[str, Any]:
        diag = self._inner.diagnostics() if hasattr(self._inner, "diagnostics") else {}
        quota_left = diag.get("quota_remaining_s")
        recent = list(self._recent)
        failed_recent = sum(1 for ok, _ in recent if not ok)
        if not self._inner.is_live:
            state, message = "mock", "A mock LLM is configured: its answers are rule-based stand-ins, not a live model."
        elif quota_left:
            state, message = "quota_exhausted", f"The daily request quota is used up; no requests are sent for about {quota_left / 60:.0f} min."
        elif not recent:
            state, message = "available", "No request has been sent yet."
        elif not recent[-1][0] and (len(recent) < 2 or not recent[-2][0]):
            state, message = "unavailable", f"The model could not be reached ({self.last_error_kind}). Automatic recovery planning is paused."
        elif not recent[-1][0] or failed_recent / len(recent) >= 0.3:
            state, message = "degraded", f"Recent calls partly failed ({failed_recent} of the last {len(recent)}); results may be delayed."
        else:
            state, message = "available", "The model answers normally."
        cost = None
        if self._price_in is not None and self._price_out is not None:
            cost = round(self.tokens_in / 1e6 * self._price_in + self.tokens_out / 1e6 * self._price_out, 6)
        return {
            "state": state,
            "message": message,
            "provider": self.name,
            "is_live_model": self._inner.is_live,
            "requests": self.calls,
            "successes": self.successes,
            "failures": dict(self.failures),
            "cache_hits": self.cache_hits,
            "latency_avg_s": round(self.latency_total_s / self.calls, 3) if self.calls else None,
            "latency_max_s": round(self.latency_max_s, 3) if self.calls else None,
            "tokens_in_estimate": self.tokens_in,
            "tokens_out_estimate": self.tokens_out,
            "cost_estimate_usd": cost,
            "cost_note": "estimate: tokens are characters / 4" if cost is not None else "no prices configured: no cost is claimed",
            "last_error": self.last_error,
            "last_error_kind": self.last_error_kind,
            "quota_resets_in_s": round(quota_left) if quota_left else None,
            "provider_counters": {k: v for k, v in diag.items() if k != "quota_remaining_s"},
        }
