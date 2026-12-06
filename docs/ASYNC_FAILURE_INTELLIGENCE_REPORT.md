# Feature 8 – Advanced Async Failure Intelligence

Mock and real-Docker results are reported separately. No real Gemini run was made. No API key is shown anywhere.

## 1. Previous gaps
- The earlier INCONCLUSIVE result was **`fileproc_worker_crash`**, not `worker_stuck`. A stopped worker has no logs or metrics of its own. The evidence margin was therefore too thin, and Safety refused (`blocked_by_safety`).
- A running container counted as "working". `/health` stayed green while no job completed.
- Queue depth, oldest-pending age, heartbeat and last success were not read at all.
- Recovery was verified only through `/health`.

## 2. Code changes
| Area | Change |
|---|---|
| `backend/app/asyncwork/` (new) | `model.py` (signals/conditions), `observer.py` (collection), `classify.py` (pure classifier), `evidence.py`, `verify.py` (job-based verification) |
| `schemas/system.py` | optional `async:` section (`AsyncConfig`: worker, queue, metric names, thresholds, verify) |
| Monitoring | confirms conditions over `confirm` rounds (no single-sample alarms) |
| Diagnosis | async conditions become evidence (`metric:<svc>:async:<kind>`) |
| `fault_analysis`, `hypothesis_validator` | async evidence counts as an anomaly and as the service's own cause (multi-fault), weight `W_ASYNC=0.30` |
| Planning / Risk | no purge/delete/replay of jobs; risk factors `queued_jobs_lost` (+3) and `jobs_in_flight` (+2) |
| Verification | `verify_async` after the SLO step, and per fault |
| API | `GET /api/systems/{id}/async`, `GET /api/incidents/{id}/async` |
| DB | column `incidents.async_state` with migration |
| Demo worker | retry counter, oldest-pending, last-success and heartbeat gauges; `MAX_RETRIES` (default 0) |
| Systems | `systems/file_processing.yaml` full, `systems/notification.yaml` partial; `commerce` has no `async:` and is unchanged |

## 3. New metrics (names come from YAML, none are hard-coded)
Queue depth, oldest pending age, worker heartbeat age, last successful completion age, completed / failed / retried in the window, p95 job duration, backlog growth per minute, throughput. `None` means "not measured" and is never shown as 0.

## 4. Condition separation
| Case | Condition |
|---|---|
| Worker fully stopped | `worker_stopped` (unreachable, or stale heartbeat) |
| Running but not processing | `worker_stalled` (confidence "inferred") |
| Redis unreachable | `queue_unreachable` (the worker is not blamed for it) |
| Piling up | `backlog_growing` |
| Constant failure / retry | `jobs_failing` / `retry_loop` |
| Very slow | `slow_processing` |
| Several at once | several conditions, handled by Multi-Fault |
| Idle / short burst | `idle` / `busy`, not a fault |

A cause is stated only when a condition is supported by measurements. With no signal the state is `no_data` ("unknown, not healthy").

## 5. Recovery and verification
- Planning: actions are only `restart` / `rollback_config`. Purging or deleting a queue and re-running a job are forbidden by instruction and covered by a test. Restarting a worker of a non-persistent queue with jobs waiting is high risk and needs approval. Without a safe action the incident stays NEEDS_ATTENTION. Intelligent Strategy ranks the options and the Counterfactual Simulator evaluates them. The sandbox does not run the async check on the real system.
- `verify_async` sends real synthetic jobs. It checks that each was queued, processed and completed, measures the wait time and compares the backlog trend before and after.
- Verdicts: FULLY_RECOVERED / PARTIALLY_RECOVERED / SLO_DEGRADED / FAILED / INCONCLUSIVE. Without enough evidence the result is never FULLY_RECOVERED.

## 6. Frontend
`AsyncPanel` shows worker status, queue depth, oldest pending, stuck jobs, throughput, p95, heartbeat, last success, failure reasons and the suggested recovery. `AsyncRecovery` shows the at-diagnosis state and the job-check results. Unmeasured values read "not measured"; a system without `async:` shows nothing.

## 7. Tests (updated after the follow-up round)

### 7.1 Follow-up findings
1. **INC-001 at start-up.** It was *not* a file-processing false alarm. The backend monitors every registered system, and the `commerce-demo` containers had been stopped for 21 h, so its incident opened while the test warmed up (all three commerce services unreachable, no evidence). The async check of the file-processing system was healthy and added no condition. Reproduced in isolation: with no fault, file-processing produced no incident of its own. With no evidence, the mock model returns no candidate and diagnosis fails closed (`invalid_output`, no action), which is the intended behaviour. I changed no detection code for it. A regression test now pins both facts.
2. **Real defect found in the follow-up run.** After the approved restart a re-analysis saw a healthy queue and overwrote the stored `async_state`, so the dashboard showed the incident as healthy "at diagnosis". Fixed with `should_store_async_state`: a healthy re-analysis no longer erases the faulty picture the action was based on. Confirmed live: `at_diagnosis` now shows `worker_stalled`.
3. **HTTP 409.** The test script posted `stop` and started the next scenario immediately. The stop is asynchronous, so the lab was still busy. The script now waits until the experiment has ended. With the lab free, `worker_crash` ran without a 409.
4. `scripts/fileproc_real_test.py` gained `--approve`. It plays the human operator only in the isolated test stack and only for file-processing incidents. It logs every approval it gives, and the backend approval flow is unchanged.

### 7.2 Automatic tests
| Test | Result |
|---|---|
| `backend/tests/test_async_failure.py`, now 39 tests (2 new: start-up noise from another system plus no invented cause; a healthy re-analysis does not erase the diagnosis state) | PASS |
| Whole backend suite | PASS: 569 tests, 0 F/E. pytest again printed no summary line, so the count was taken from the dots; `-rfE` listed no failures |
| Demo app tests: fileproc 14, notification 18 | PASS |
| `compileall`, `tsc -b`, `npm run build`, `docker compose config` | PASS |
| `zero_code_check.py verify` | PASS (0 undeclared changes, 0 hard-coded identifiers) |

### 7.3 Real Docker (mock LLM, small runs, not benchmarks)
| Test | Result |
|---|---|
| Healthy system: idle, `verify_async` | PASS (2/2 jobs, wait about 0.28 s) |
| Worker stopped / restarted | PASS: `worker_stopped`, verify FAILED, then FULLY_RECOVERED |
| Redis stopped / restored | PASS: `queue_unreachable` (the worker is not blamed), then FULLY_RECOVERED |
| `fileproc_worker_stalled`, human approval, restart, job-based verification | PASS in 2 of 3 runs. Detection after 28-29 s, RCA hit `worker`, restart rated high risk, approval given by the scripted operator. Verification: FULLY_RECOVERED, 2/2 test jobs, wait 0.28-0.30 s, SLO FULLY_RECOVERED, async check FULLY_RECOVERED. The first run without `--approve` ended `timed_out` (correct: nobody approved). In the run after the `async_state` fix the final outcome was `recovered` with the faulty `at_diagnosis` stored. One run (between the two) ended `partially_recovered` and its cause was not recorded (the verification detail was not yet printed). It is not explained. |
| Slow-but-nonzero classifier, live | PASS: with the chaos delay of 25 s per job the worker finishes 1 job per 25 s with a fresh last success. `worker_stalled` appeared 25 s after the injection and held while the backlog grew to 50 (without the fix this state read "healthy"). |
| `fileproc_worker_crash` with the new code | PASS: RCA hit `worker`, diagnosis no longer inconclusive (`worker_stopped` evidence), Safety approved, restart with approval, verification passed (job-based check FULLY_RECOVERED). Earlier result was `blocked_by_safety`. |
| Cleanup after every real run | PASS: `cleanup_ok=True`, the system healthy again, chaos removed, ports 8000/8200 free |
| Real Gemini | NOT TESTED (not requested) |
| Full benchmark / repeated experiments | NOT TESTED (out of scope) |

## 8. Remaining limitations
- `recovery_state` and the top-level `verification` field of an incident are `PARTIALLY_RECOVERED` / `not_started` in the multi-fault display although the per-fault verification and the verification decision say FULLY_RECOVERED. The decision log is the reliable source. I did not investigate this display difference.
- One of three stalled runs ended `partially_recovered` for a reason I did not capture. A single mock run cannot show how often it happens.
- `worker_stalled` is an inference from measurements and is labelled "inferred".
- `notification.yaml` has only depth and processed counts (partial), so some conditions cannot be seen there.
- The demo queue is not persistent, so a worker restart can lose jobs. This is why approval is required.
- Verification submits synthetic jobs. They are visible in the system's own job list.
- Thresholds are system-specific and set by hand in YAML.
- While other registered systems have their containers down, the backend opens (correct) incidents for them. The mock model cannot diagnose them without evidence. This is noise in a test run, not a defect of this feature.
