"""Verification of an asynchronous recovery with real synthetic jobs: /health says the worker answers; only a job that goes through says it works."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
from pydantic import BaseModel, Field

from app.asyncwork.classify import assess_async
from app.asyncwork.observer import collect_async
from app.schemas.system import SystemConfig
from app.tools.prometheus import PrometheusClient

CURRENT_KINDS = {"queue_unreachable", "worker_stopped", "worker_stalled"}  # what is wrong NOW; windowed ratios still contain the time before the repair


class JobCheck(BaseModel):
    index: int
    job_id: str | None = None
    accepted: bool = False
    queued_seen: bool = False
    status: str | None = None
    done: bool = False
    failed: bool = False
    wait_s: float | None = None
    error: str | None = None


class AsyncVerification(BaseModel):
    state: str  # FULLY_RECOVERED | PARTIALLY_RECOVERED | SLO_DEGRADED | FAILED | INCONCLUSIVE
    ok: bool
    summary: str
    jobs: list[JobCheck] = Field(default_factory=list)
    queue_depth_before: float | None = None
    queue_depth_after: float | None = None
    backlog_trend: str = "not_measured"  # shrinking | not_shrinking | none | not_measured
    max_wait_s: float | None = None
    problems: list[str] = Field(default_factory=list)


async def _depth(http: httpx.AsyncClient, system: SystemConfig, prom: PrometheusClient | None) -> float | None:
    cfg = system.async_work
    if prom is None or cfg is None or not cfg.metrics.queue_depth:
        return None
    try:
        rows = await prom.query(f'max({cfg.metrics.queue_depth}{{service="{cfg.worker}"}})')
    except Exception:  # noqa: BLE001
        return None
    return rows[0][1] if rows else None


async def _run_job(http: httpx.AsyncClient, system: SystemConfig, index: int) -> JobCheck:
    v = system.async_work.verify  # type: ignore[union-attr]
    job = JobCheck(index=index)
    started = time.monotonic()
    try:
        resp = await http.request(v.method, str(v.submit_url), json=v.body, timeout=5.0)  # type: ignore[union-attr]
        if resp.status_code >= 300:
            job.error = f"submit answered HTTP {resp.status_code}"
            return job
        job.job_id = str(resp.json().get(v.id_field))  # type: ignore[union-attr]
    except (httpx.HTTPError, ValueError, AttributeError) as exc:
        job.error = f"submit failed ({type(exc).__name__})"
        return job
    if not job.job_id or job.job_id == "None":
        job.error = f"submit did not return a job id ('{v.id_field}')"  # type: ignore[union-attr]
        return job
    job.accepted = True
    url = v.status_url.format(id=job.job_id)  # type: ignore[union-attr]
    deadline = started + v.max_wait_s  # type: ignore[union-attr]
    while True:
        try:
            body: Any = (await http.get(url, timeout=5.0)).json()
            job.status = str(body.get(v.status_field)) if isinstance(body, dict) else None  # type: ignore[union-attr]
        except (httpx.HTTPError, ValueError):
            job.status = None
        if job.status is not None and not job.queued_seen and (job.status in v.queued_values or job.status in v.done_values):  # type: ignore[union-attr]
            job.queued_seen = True
        if job.status in v.done_values:  # type: ignore[union-attr]
            job.done, job.wait_s = True, round(time.monotonic() - started, 3)
            return job
        if job.status in v.failed_values:  # type: ignore[union-attr]
            job.failed, job.wait_s = True, round(time.monotonic() - started, 3)
            return job
        if time.monotonic() >= deadline:
            return job
        await asyncio.sleep(v.poll_interval_s)  # type: ignore[union-attr]


async def verify_async(http: httpx.AsyncClient, system: SystemConfig) -> AsyncVerification:
    cfg = system.async_work
    if cfg is None or cfg.verify is None or not cfg.verify.enabled:
        raise ValueError("no async verification configured")
    v = cfg.verify
    prom = PrometheusClient.for_system(http, system) if system.prometheus_url else None
    before = await _depth(http, system, prom)
    jobs = [await _run_job(http, system, i + 1) for i in range(v.jobs)]  # one after the other: each one's wait is its own
    await asyncio.sleep(1.2 if prom is not None and cfg.metrics.queue_depth else 0)  # the depth gauge is refreshed about once a second
    after = await _depth(http, system, prom)
    problems: list[str] = []
    done = [j for j in jobs if j.done]
    for j in jobs:
        if j.error:
            problems.append(f"job {j.index}: {j.error}")
        elif j.failed:
            problems.append(f"job {j.index} ({j.job_id}) was processed but FAILED")
        elif not j.done:
            problems.append(f"job {j.index} ({j.job_id}) was not completed within {v.max_wait_s:g} s (last status: {j.status})")
        elif not j.queued_seen:
            problems.append(f"job {j.index}: it never showed up as queued/processing (status {j.status})")
    waits = [j.wait_s for j in done if j.wait_s is not None]
    trend = "not_measured"
    if before is not None and after is not None:
        trend = "none" if before < cfg.thresholds.min_backlog and after < cfg.thresholds.min_backlog else "shrinking" if after < before else "not_shrinking"
    if trend == "not_shrinking":
        problems.append(f"the queue did not shrink ({before:.0f} -> {after:.0f} waiting)")
    # what is wrong right now (an alive-but-silent worker, an unreachable queue) even though one job slipped through
    current: list[str] = []
    try:
        report = assess_async(system, await collect_async(http, system, prom))
        current = [c.summary for c in report.conditions if c.kind in CURRENT_KINDS]
    except Exception:  # noqa: BLE001 - the jobs themselves are the evidence; this is only a second opinion
        pass
    problems += current

    if not jobs or all(j.error for j in jobs):
        state = "FAILED"
    elif len(done) == 0:
        state = "FAILED"
    elif len(done) < len(jobs) or current:
        state = "PARTIALLY_RECOVERED"
    elif trend == "not_shrinking":
        state = "PARTIALLY_RECOVERED"
    elif before is not None and before >= cfg.thresholds.min_backlog and trend == "not_measured":
        state = "INCONCLUSIVE"
    elif v.soft_wait_s is not None and waits and max(waits) > v.soft_wait_s:
        state = "SLO_DEGRADED"
        problems.append(f"a job needed {max(waits):.1f} s (acceptable: {v.soft_wait_s:g} s)")
    elif not all(j.queued_seen for j in jobs):
        state = "INCONCLUSIVE"  # done, but the queued state was never observed: the path through the queue is not proven
    else:
        state = "FULLY_RECOVERED"
    ok = state == "FULLY_RECOVERED"
    summary = (
        f"{len(done)}/{len(jobs)} test job(s) went through queue and worker" + (f", wait {min(waits):.2f}-{max(waits):.2f} s" if waits else "")
        + (f"; queue {before:.0f} -> {after:.0f}" if before is not None and after is not None else "; queue depth not measured")
        + ("" if ok else "; " + "; ".join(problems[:3]))
    )
    return AsyncVerification(state=state, ok=ok, summary=summary, jobs=jobs, queue_depth_before=before, queue_depth_after=after, backlog_trend=trend, max_wait_s=max(waits) if waits else None, problems=problems)
