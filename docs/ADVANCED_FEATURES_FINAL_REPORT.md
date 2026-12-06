# Advanced features 5–7 – final report

## Scope
Crash-proof orchestration (5), SLO-aware self-healing (6), zero-code transfer to a third system (7). Details: `CRASH_PROOF_ORCHESTRATION_REPORT.md`, `SLO_AWARE_SELF_HEALING_REPORT.md`, `ZERO_CODE_TRANSFER_REPORT.md`.

## Verification status
| Check | Result |
|---|---|
| Python compileall (backend, executor, scripts, demo-apps) | PASS |
| `pytest backend/tests` (incl. executor security, FastAPI endpoints, LangGraph workflow, features 1–4, new 27+27+15 tests) | PASS – all dots, 0 failures (mock/fake HTTP/fake Docker) |
| `pytest demo-apps/fileproc/tests` (11), `demo-apps/notification/tests` (18) | PASS (run separately; same-named `common` packages collide in one session) |
| `tsc -b`, `npm run build` | PASS |
| `docker compose config` (main, +fileproc, +chaos, sim, sim.fileproc) | PASS |
| Zero-code check | PASS: 0 hardcoded identifiers, 8 declared general-purpose changes, 0 undeclared |
| Real Docker – third system | PARTIAL: worker_stuck recovered; worker_crash blocked_by_safety (inconclusive diagnosis); queue_down, api_latency, two_faults NOT run on real Docker |
| Real Docker – crash/kill of the backend mid-recovery | NOT TESTED (simulated crash in tests only) |
| Real Gemini | NOT TESTED (mock LLM everywhere) |
| Benchmarks / ablations | NOT RUN (by instruction) |

## Mock vs real
Mock/fake: all pytest suites. Real Docker: one short run each of two Chaos Lab scenarios on the file-processing system, SLO verification against live services, simulator sandbox once, Prometheus scrape of the new system. Mock LLM only.

## Bugs found and fixed during this work
1. Simulator sandbox verification ran the real-system SLO stabilization window → 5 simulation tests timed out. Fixed (`check_slo=False`).
2. Prometheus queries mixed systems with equal service ids (found in a real run). Fixed with system-scoped queries; declared in the zero-code report.
3. Dashboard showed approvals/run counts of all systems on every system page. Fixed (filtered by incident ids).

## Limitations
* Hard-kill detection waits for the run lease (30 s); checkpoints are per node, not per instruction.
* Docker actions are *at-most-once-attempted with reconciliation*, not exactly-once; unknown outcomes need verification or a person.
* Stopped worker → diagnosis inconclusive → no automatic action (safe, but no recovery).
* SLO windows depend on histogram buckets; budget is a rolling window.
* Memory not exercised on the third system.

## Open security risks
Approver token/local-only guard on approvals and reconcile remains the only human gate; the lab and executor are local-only demo tools; compose files bind to 127.0.0.1; no secrets were printed or stored in reports.

## Strongest jury features
Crash-proof resume with action ledger and honest "unknown" state; SLO verdicts that refuse to call a degraded service recovered; the same unchanged agents running a third system (with a hash-based proof and an honest list of the one fix); counterfactual sandbox on the new system.

## Recommended final experiments
Real run of all 5 fileproc scenarios (3 repetitions) with mock and Gemini; kill -9 of the backend during a real recovery on each system; SLO degraded-recovery scenario (latency) end to end; ablation incl. SLO on/off.
