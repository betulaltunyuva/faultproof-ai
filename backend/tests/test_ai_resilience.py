"""AI failure resilience: error kinds, retries, quota, rate limit, status, cache, deterministic fallback, no key leaks."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from app.adapters.system_registry import SystemRegistry
from app.agents.base import AgentRunError
from app.agents.diagnosis_agent import DiagnosisAgent
from app.agents.orchestrator import Orchestrator
from app.agents.risk import assess_risk
from app.llm import GeminiProvider, MeteredProvider, MockProvider
from app.llm.base import (
    LLMAuthError,
    LLMConnectionError,
    LLMError,
    LLMInvalidOutput,
    LLMProvider,
    LLMQuotaExhausted,
    LLMRateLimited,
    LLMTimeout,
    LLMUnavailable,
)
from app.main import create_app
from app.schemas.analysis import DiagnosisResult
from app.schemas.incident import IncidentRecord
from app.schemas.system import SystemConfig
from tests.test_analysis_agents import SYSTEM as BASE
from tests.test_analysis_agents import World
from tests.test_recovery_pipeline import Rig, make_system

pytestmark = pytest.mark.anyio

# A fake key with the real format. Built from parts so secret scanners do not mistake the test for a leak.
KEY = "AIza" + "SyDUMMYKEY0123456789abcdefghijklmn"
GOOD = json.dumps({"candidates": [{"service": "db", "reason": "r", "evidence_ids": ["x"], "confidence": 0.5}], "uncertainties": []})


def gemini_reply(text: str = GOOD) -> httpx.Response:
    return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": text}]}}]})


def error_reply(status: int, message: str = "boom", details: list | None = None, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(status, json={"error": {"message": message, "details": details or []}}, headers=headers)


class Clock:
    """A fake monotonic clock that fake sleeping advances."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def provider(script: list[Any], clock: Clock | None = None, **kwargs: Any) -> tuple[GeminiProvider, list[httpx.Request], Clock]:
    clock = clock or Clock()
    seen: list[httpx.Request] = []
    steps = list(script)

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        step = steps.pop(0) if steps else steps_last[0]
        if isinstance(step, Exception):
            raise step
        return step

    steps_last = [script[-1]]
    return GeminiProvider("gemini-test", KEY, transport=httpx.MockTransport(handler), sleep=clock.sleep, clock=clock, **kwargs), seen, clock


QUOTA_DETAILS = [{"violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel"}]}, {"retryDelay": "600s"}]


# --- Gemini: every failure has its own type -------------------------------------------------


@pytest.mark.parametrize(
    ("response", "expected"),
    [
        (error_reply(429, "slow down"), LLMRateLimited),
        (error_reply(503, "overloaded"), LLMUnavailable),
        (error_reply(500, "internal"), LLMUnavailable),
        (error_reply(403, "API key not valid"), LLMAuthError),
        (error_reply(401, "unauthenticated"), LLMAuthError),
        (error_reply(404, "model not found"), LLMAuthError),
    ],
)
async def test_http_failures_have_their_own_types(response: httpx.Response, expected: type) -> None:
    gemini, seen, _ = provider([response], max_retries=1)
    with pytest.raises(expected) as err:
        await gemini.complete("t", "i", {})
    assert expected.kind == err.value.kind
    expected_requests = 2 if response.status_code in (429, 503) else 1  # only 429/503 are retried
    assert len(seen) == expected_requests


async def test_timeouts_and_connection_errors_are_retried_then_reported_as_themselves() -> None:
    gemini, seen, clock = provider([httpx.ReadTimeout("slow")], max_network_retries=2)
    with pytest.raises(LLMTimeout):
        await gemini.complete("t", "i", {})
    assert len(seen) == 3 and len(clock.sleeps) == 2 and clock.sleeps[1] > clock.sleeps[0]

    gemini, seen, _ = provider([httpx.ConnectError("refused")], max_network_retries=1)
    with pytest.raises(LLMConnectionError, match="ConnectError"):
        await gemini.complete("t", "i", {})
    assert len(seen) == 2


async def test_a_transient_network_error_is_survived() -> None:
    gemini, _, _ = provider([httpx.ConnectError("blip"), gemini_reply()])
    assert await gemini.complete("t", "i", {}) == GOOD
    assert gemini.diagnostics()["retries"] == 1


async def test_daily_quota_stops_all_further_requests_until_it_resets() -> None:
    gemini, seen, clock = provider([error_reply(429, "quota", QUOTA_DETAILS), gemini_reply()])
    with pytest.raises(LLMQuotaExhausted, match="daily quota exhausted") as first:
        await gemini.complete("t", "i", {})
    assert first.value.retry_after_s == 600 and len(seen) == 1
    for _ in range(3):  # no HTTP request is wasted while the quota is gone
        with pytest.raises(LLMQuotaExhausted, match="no request sent"):
            await gemini.complete("t", "i", {})
    assert len(seen) == 1 and gemini.diagnostics()["quota_blocked"] == 3 and gemini.diagnostics()["quota_remaining_s"] > 0
    clock.now += 601  # the quota window has passed: the next call really goes out
    assert await gemini.complete("t", "i", {}) == GOOD and len(seen) == 2
    assert gemini.diagnostics()["quota_remaining_s"] is None


async def test_client_side_rate_limit_spreads_requests() -> None:
    gemini, seen, clock = provider([gemini_reply()], max_requests_per_minute=2)
    for _ in range(3):
        await gemini.complete("t", "i", {})
    assert len(seen) == 3 and clock.sleeps and clock.sleeps[0] > 50  # the third request waited for the window
    assert gemini.diagnostics()["throttled_waits"] >= 1


async def test_a_server_that_echoes_the_key_cannot_leak_it() -> None:
    for response in (error_reply(400, f"bad request, key {KEY} is invalid"), error_reply(403, f"denied {KEY}"), error_reply(429, f"quota {KEY}", QUOTA_DETAILS)):
        gemini, _, _ = provider([response], max_retries=0)
        with pytest.raises(LLMError) as err:
            await gemini.complete("t", "i", {})
        assert KEY not in str(err.value) and "redacted" in str(err.value)
        assert KEY not in repr(gemini)


# --- the wrapper: status, counters, cache ---------------------------------------------------


class FakeLive(LLMProvider):
    """A 'live' provider that follows a script of results (an exception to raise, or text to return)."""

    name = "fake-live"
    is_live = True

    def __init__(self, *script: Any) -> None:
        self.script = list(script)
        self.calls = 0
        self.quota_left: float | None = None

    async def complete(self, task: str, instructions: str, payload: dict[str, Any]) -> str:
        self.calls += 1
        step = self.script.pop(0) if self.script else GOOD
        if isinstance(step, Exception):
            raise step
        return step

    def diagnostics(self) -> dict[str, Any]:
        return {"quota_remaining_s": self.quota_left, "retries": 0}


async def ask(wrapper: MeteredProvider, payload: dict[str, Any] | None = None):  # type: ignore[no-untyped-def]
    return await wrapper.generate_structured("diagnosis", "i", payload or {"n": 1}, DiagnosisResult)


async def test_status_follows_what_really_happened() -> None:
    inner = FakeLive(GOOD, LLMTimeout("t"), LLMTimeout("t"), GOOD)
    meter = MeteredProvider(inner, cache_ttl_s=0)
    assert meter.status()["state"] == "available" and meter.status()["requests"] == 0
    await ask(meter)
    assert meter.status()["state"] == "available"
    with pytest.raises(LLMTimeout):
        await ask(meter)
    assert meter.status()["state"] == "degraded"
    with pytest.raises(LLMTimeout):
        await ask(meter)
    status = meter.status()
    assert status["state"] == "unavailable" and status["failures"] == {"timeout": 2} and status["last_error_kind"] == "timeout"
    await ask(meter)  # it came back
    assert meter.status()["state"] in ("degraded", "available") and meter.status()["state"] != "unavailable"


async def test_quota_exhausted_is_its_own_state_and_clears() -> None:
    inner = FakeLive(LLMQuotaExhausted("daily quota exhausted"))
    meter = MeteredProvider(inner, cache_ttl_s=0)
    with pytest.raises(LLMQuotaExhausted):
        await ask(meter)
    inner.quota_left = 1800
    status = meter.status()
    assert status["state"] == "quota_exhausted" and status["quota_resets_in_s"] == 1800 and "30 min" in status["message"]
    inner.quota_left = None
    assert meter.status()["state"] != "quota_exhausted"


async def test_the_mock_is_never_presented_as_a_live_model() -> None:
    meter = MeteredProvider(MockProvider())
    status = meter.status()
    assert status["state"] == "mock" and status["is_live_model"] is False and "not a live model" in status["message"]


async def test_identical_requests_are_answered_from_the_cache_but_invalid_answers_are_not() -> None:
    inner = FakeLive()
    meter = MeteredProvider(inner)
    first = await ask(meter)
    assert (await ask(meter)) == first and inner.calls == 1 and meter.status()["cache_hits"] == 1
    await ask(meter, {"n": 2})  # a different payload is a different question
    assert inner.calls == 2

    broken = FakeLive("not json at all", GOOD)
    meter = MeteredProvider(broken)
    with pytest.raises(LLMInvalidOutput):
        await ask(meter)
    await ask(meter)  # the retry asks again (the invalid answer was not cached)
    assert broken.calls == 2 and meter.status()["failures"] == {"invalid_output": 1}


async def test_counters_latency_tokens_and_optional_cost() -> None:
    ticks = iter([0.0, 2.0, 2.0, 5.0])
    meter = MeteredProvider(FakeLive(), cache_ttl_s=0, clock=lambda: next(ticks), price_in_per_1m=1.0, price_out_per_1m=2.0)
    await ask(meter)
    await ask(meter, {"n": 2})
    status = meter.status()
    assert status["requests"] == 2 and status["successes"] == 2 and status["latency_avg_s"] == 2.5 and status["latency_max_s"] == 3.0
    assert status["tokens_in_estimate"] > 0 and status["cost_estimate_usd"] > 0 and "estimate" in status["cost_note"]
    assert MeteredProvider(FakeLive()).status()["cost_estimate_usd"] is None  # no prices: no cost claimed


def test_status_endpoint_labels_the_mock_and_hides_everything_secret() -> None:
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    with TestClient(create_app(registry=SystemRegistry({}), http=http, start_monitoring=True, llm=MockProvider())) as client:
        body = client.get("/api/llm/status").json()
    assert body["state"] == "mock" and body["is_live_model"] is False and "key" not in json.dumps(body).lower()
    with TestClient(create_app(registry=SystemRegistry({}), http=http)) as client:
        assert client.get("/api/llm/status").json()["state"] == "not_configured"


# --- deterministic fallback -----------------------------------------------------------------


class Down(MockProvider):
    is_live = True

    def __init__(self, error: Exception, tasks: set[str] | None = None) -> None:
        self.error, self.tasks, self.calls = error, tasks, []

    async def complete(self, task: str, instructions: str, payload: dict[str, Any]) -> str:
        self.calls.append(task)
        if self.tasks is None or task in self.tasks:
            raise self.error
        return await super().complete(task, instructions, payload)


def with_fallback(system: SystemConfig, on: bool = True) -> SystemConfig:
    data = system.model_dump(mode="json")
    data["analysis"]["deterministic_fallback"] = on
    return SystemConfig.model_validate(data)


def record() -> IncidentRecord:
    return IncidentRecord(incident_id="INC-001", system_id="fake", affected_services=["api", "worker"], symptoms=["x"], detected_at="t", updated_at="t")


async def test_diagnosis_falls_back_to_a_rule_based_ranking_when_the_model_is_down() -> None:
    http = httpx.AsyncClient(transport=httpx.MockTransport(World().handler))
    agent = DiagnosisAgent(with_fallback(BASE), http, Down(LLMUnavailable("503")))
    run = await agent.run(record())
    assert run.source == "fallback" and "503" in run.fallback_reason
    assert run.result.candidates[0].service == "db" and run.result.candidates[0].evidence_ids  # graph + evidence only
    assert "language model was unavailable" in run.result.uncertainties[0] and "rule-based" in run.result.uncertainties[0]
    with pytest.raises(AgentRunError, match="503"):  # without the switch the failure stays a failure
        await DiagnosisAgent(with_fallback(BASE, False), http, Down(LLMUnavailable("503"))).run(record())


async def test_a_wrong_answer_is_not_a_reason_to_fall_back() -> None:
    http = httpx.AsyncClient(transport=httpx.MockTransport(World().handler))
    with pytest.raises(AgentRunError) as err:
        await DiagnosisAgent(with_fallback(BASE), http, Down(LLMInvalidOutput("bad json"))).run(record())
    assert err.value.status == "invalid_output"


async def test_with_the_model_down_nothing_is_executed_and_no_plan_is_invented(tmp_path: Path) -> None:
    rig = Rig(tmp_path, with_fallback(make_system()), Down(LLMUnavailable("503")))
    outcome = await rig.run()
    assert outcome.status == "failed" and outcome.failed_stage == "planning"
    assert rig.docker.restarted == [] and rig.executor_log() == []
    assert rig.agents().count("recovery") == 0 and "safety" not in rig.agents()
    stored = rig.stored()
    assert stored.diagnosis_source == "fallback" and stored.proposed_action is None and stored.recovery_status == "not_started"
    diagnosis = next(d for d in rig.repo.list_decisions(rig.incident.incident_id) if d.agent == "diagnosis")
    assert diagnosis.output["source"] == "fallback" and diagnosis.output["fallback_reason"]


async def test_model_back_for_planning_means_a_riskier_action_that_needs_a_human() -> None:
    incident = record().model_copy(update={"diagnosis_source": "fallback", "proposed_action": None})
    from app.schemas.incident import ProposedAction

    incident = incident.model_copy(update={"proposed_action": ProposedAction(type="restart", target="fake-api")})
    system = make_system()
    plain = assess_risk(system, incident.model_copy(update={"diagnosis_source": "llm"}))
    fallback = assess_risk(system, incident)
    assert fallback.points == plain.points + 2 and "fallback_diagnosis" in {f.name for f in fallback.factors}


async def test_the_source_of_a_diagnosis_is_recorded_honestly(tmp_path: Path) -> None:
    rig = Rig(tmp_path, make_system())  # the mock
    await rig.run()
    assert rig.stored().diagnosis_source == "mock"

    class Live(MockProvider):
        is_live = True

    rig = Rig(tmp_path / "live", make_system(), Live()) if (tmp_path / "live").mkdir() is None else None
    await rig.run()
    assert rig.stored().diagnosis_source == "llm"


async def test_a_recovery_is_never_called_successful_without_verification(tmp_path: Path) -> None:
    """Even if everything about the model goes well, 'recovered' needs a passed verification."""
    rig = Rig(tmp_path, make_system())
    rig.world.broken = True
    rig.docker.heals_on = set()  # the restart executes but fixes nothing
    outcome = await rig.run()
    assert outcome.status != "recovered" and rig.stored().verification_status == "failed"


# --- an overloaded model must not eat the daily quota (seen live on 2026-12-14/15) -----------------------------------------------


async def test_an_overload_is_retried_once_then_no_request_is_sent_during_a_cooldown() -> None:
    overloaded = error_reply(503, "This model is currently experiencing high demand.")
    gemini, seen, clock = provider([overloaded], max_overload_wait_s=0)  # waiting out a short pause is tested below
    with pytest.raises(LLMUnavailable, match="503"):
        await gemini.complete("diagnosis", "i", {})
    assert len(seen) == 2 and clock.sleeps == [20.0]  # one retry, after a longer wait than a rate limit gets
    with pytest.raises(LLMUnavailable, match="no request sent") as err:
        await gemini.complete("planning", "i", {})
    assert len(seen) == 2 and err.value.retry_after_s == pytest.approx(60.0)  # the second call costs nothing
    assert gemini.diagnostics()["overload_blocked"] == 1
    clock.now += 61
    with pytest.raises(LLMUnavailable, match="503"):
        await gemini.complete("planning", "i", {})
    assert len(seen) == 4 and gemini.overload_remaining_s() == pytest.approx(120.0)  # still overloaded: the pause doubles


async def test_the_overload_cooldown_is_capped_and_a_good_answer_ends_it() -> None:
    gemini, seen, clock = provider([error_reply(503)] * 12 + [gemini_reply()], max_overload_retries=0)
    for _ in range(6):
        with pytest.raises(LLMUnavailable):
            await gemini.complete("t", "i", {})
        clock.now += gemini.overload_remaining_s() + 1
    assert len(seen) == 6
    with pytest.raises(LLMUnavailable):
        await gemini.complete("t", "i", {})
    assert gemini.overload_remaining_s() == pytest.approx(600.0)  # 60, 120, 240, 480, 600, 600 ...
    gemini, seen, clock = provider([error_reply(503), gemini_reply(), error_reply(503)], max_overload_retries=0)
    with pytest.raises(LLMUnavailable):
        await gemini.complete("t", "i", {})
    clock.now += 61
    assert await gemini.complete("t", "i", {}) == GOOD
    with pytest.raises(LLMUnavailable):
        await gemini.complete("t", "i", {})
    assert gemini.overload_remaining_s() == pytest.approx(60.0)  # the streak started again


async def test_a_call_that_keeps_timing_out_also_pauses_the_next_request() -> None:
    gemini, seen, _ = provider([httpx.ReadTimeout("slow")], max_network_retries=1, max_overload_wait_s=0)
    with pytest.raises(LLMTimeout):
        await gemini.complete("t", "i", {})
    with pytest.raises(LLMUnavailable, match="no request sent"):
        await gemini.complete("t", "i", {})
    assert len(seen) == 2


async def test_rate_limits_keep_their_own_larger_retry_budget() -> None:
    gemini, seen, _ = provider([error_reply(429, "slow down")] * 3 + [gemini_reply()])
    assert await gemini.complete("t", "i", {}) == GOOD
    assert len(seen) == 4 and gemini.overload_remaining_s() is None


async def test_a_call_during_a_short_overload_pause_waits_it_out_instead_of_failing() -> None:
    """Failing at once made the experiment repeat the whole analysis (seen on 2026-12-16), which costs more requests than waiting."""
    gemini, seen, clock = provider([error_reply(503, "high demand"), gemini_reply()], max_overload_retries=0)
    with pytest.raises(LLMUnavailable):
        await gemini.complete("diagnosis", "i", {})
    assert await gemini.complete("planning", "i", {}) == GOOD
    assert len(seen) == 2 and clock.sleeps == [pytest.approx(60.0)] and gemini.diagnostics()["overload_waits"] == 1
    gemini, seen, clock = provider([error_reply(503)], max_overload_retries=0)
    for _ in range(2):
        with pytest.raises(LLMUnavailable):
            await gemini.complete("t", "i", {})  # the second call waits 60 s, is refused again: the pause becomes 120 s
    with pytest.raises(LLMUnavailable, match="no request sent"):
        await gemini.complete("t", "i", {})  # a long pause is not waited for
    assert len(seen) == 2


async def test_a_wait_that_ends_a_moment_early_still_sends_the_request() -> None:
    """Seen live on 2026-12-21: after waiting out the pause, 'no request sent for about 0s more' refused the call."""
    clock = Clock()

    async def early_sleep(seconds: float) -> None:  # a timer that wakes 50 ms early
        clock.sleeps.append(seconds)
        clock.now += seconds - 0.05

    gemini, seen, _ = provider([error_reply(503), gemini_reply()], clock=clock, max_overload_retries=0)
    gemini._sleep = early_sleep
    with pytest.raises(LLMUnavailable):
        await gemini.complete("diagnosis", "i", {})
    assert await gemini.complete("planning", "i", {}) == GOOD
    assert len(seen) == 2
