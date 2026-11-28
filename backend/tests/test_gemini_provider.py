"""Gemini provider against a mocked HTTP API (no network, no real key)."""

from __future__ import annotations

import json

import httpx
import pytest

from app.llm import GeminiProvider, LLMError, LLMInvalidOutput, create_provider
from app.schemas.analysis import DiagnosisResult

KEY = "test-secret-key-123"
ANSWER = {"candidates": [{"service": "db", "reason": "r", "evidence_ids": ["x"], "confidence": 0.5}]}


def gemini_reply(text: str) -> httpx.Response:
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": text}]}}]})


def make(handler, sleeps: list[float] | None = None, **kwargs) -> GeminiProvider:  # type: ignore[no-untyped-def]
    async def fake_sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)

    return GeminiProvider(
        "gemini-test", KEY, transport=httpx.MockTransport(handler), sleep=fake_sleep, **kwargs
    )


@pytest.mark.anyio
async def test_sends_key_in_header_and_returns_validated_object() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return gemini_reply(json.dumps(ANSWER))

    result = await make(handler).generate_structured("diagnosis", "be helpful", {"a": 1}, DiagnosisResult)
    assert result.candidates[0].service == "db"

    request = seen[0]
    assert KEY not in str(request.url)  # the key is never put in the URL
    assert request.headers["x-goog-api-key"] == KEY
    assert request.url.path.endswith("/models/gemini-test:generateContent")
    body = json.loads(request.content)
    assert body["systemInstruction"]["parts"][0]["text"] == "be helpful"
    assert body["generationConfig"]["responseMimeType"] == "application/json"


@pytest.mark.anyio
async def test_retries_after_429_with_a_short_wait() -> None:
    replies = [429, 429, 200]
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        status = replies.pop(0)
        return httpx.Response(429, json={"error": {"message": "quota"}}) if status == 429 else gemini_reply(json.dumps(ANSWER))

    result = await make(handler, sleeps).generate_structured("diagnosis", "", {}, DiagnosisResult)
    assert result.candidates and replies == []
    assert len(sleeps) == 2 and all(0 < s <= 30 for s in sleeps)
    assert sleeps[1] > sleeps[0]  # exponential backoff without a server hint


@pytest.mark.anyio
async def test_honours_server_retry_hint_but_caps_it() -> None:
    sleeps: list[float] = []
    replies = [
        httpx.Response(429, headers={"retry-after": "7"}),
        httpx.Response(429, json={"error": {"details": [{"retryDelay": "500s"}]}}),
        gemini_reply(json.dumps(ANSWER)),
    ]
    await make(lambda r: replies.pop(0), sleeps).generate_structured("diagnosis", "", {}, DiagnosisResult)
    assert sleeps == [7.0, 30.0]  # hint used; an absurdly long one is capped


@pytest.mark.anyio
async def test_gives_up_after_max_retries_without_leaking_the_key() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, json={"error": {"message": "quota exceeded"}})

    with pytest.raises(LLMError) as err:
        await make(handler, max_retries=2).complete("diagnosis", "", {})
    assert calls == 3  # first try + 2 retries
    assert "429" in str(err.value) and KEY not in str(err.value)


@pytest.mark.anyio
async def test_retries_temporary_overload_503() -> None:
    replies = [httpx.Response(503, json={"error": {"message": "high demand"}}), gemini_reply(json.dumps(ANSWER))]
    sleeps: list[float] = []
    result = await make(lambda r: replies.pop(0), sleeps).generate_structured("diagnosis", "", {}, DiagnosisResult)
    assert result.candidates and len(sleeps) == 1


@pytest.mark.anyio
async def test_daily_quota_exhaustion_is_not_retried_and_says_so() -> None:
    calls = 0
    body = {"error": {"message": "You exceeded your current quota", "details": [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure", "violations": [
            {"quotaMetric": "generate_content_free_tier_requests", "quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]},
        {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "49957s"}]}}

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, json=body)

    sleeps: list[float] = []
    with pytest.raises(LLMError, match="daily quota exhausted") as err:
        await make(handler, sleeps).complete("diagnosis", "", {})
    assert calls == 1 and sleeps == []  # no pointless waiting
    assert "49957" in str(err.value) and KEY not in str(err.value)


@pytest.mark.anyio
async def test_other_http_errors_are_not_retried() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(400, json={"error": {"message": "API key not valid"}})

    with pytest.raises(LLMError, match="400"):
        await make(handler).complete("diagnosis", "", {})
    assert calls == 1


@pytest.mark.anyio
@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"candidates": [{"finishReason": "SAFETY"}]}),
        httpx.Response(200, json={"promptFeedback": {"blockReason": "OTHER"}}),
        gemini_reply("   "),
    ],
)
async def test_unusable_answers_raise_llm_error(response: httpx.Response) -> None:
    with pytest.raises(LLMError):
        await make(lambda r: response).complete("diagnosis", "", {})


@pytest.mark.anyio
async def test_non_json_text_is_invalid_output_not_passed_on() -> None:
    with pytest.raises(LLMInvalidOutput):
        await make(lambda r: gemini_reply("The database seems down.")).generate_structured(
            "diagnosis", "", {}, DiagnosisResult
        )


@pytest.mark.anyio
async def test_thought_parts_are_ignored() -> None:
    reply = httpx.Response(
        200,
        json={"candidates": [{"content": {"parts": [{"text": "thinking...", "thought": True}, {"text": json.dumps(ANSWER)}]}}]},
    )
    result = await make(lambda r: reply).generate_structured("diagnosis", "", {}, DiagnosisResult)
    assert result.candidates[0].service == "db"


def test_create_provider_and_configuration_errors() -> None:
    provider = create_provider("gemini", "gemini-test", KEY)
    assert isinstance(provider, GeminiProvider)
    assert KEY not in repr(provider)
    with pytest.raises(LLMError, match="LLM_API_KEY"):
        create_provider("gemini", "gemini-test", "")
    with pytest.raises(LLMError, match="LLM_MODEL"):
        create_provider("gemini", "", KEY)
