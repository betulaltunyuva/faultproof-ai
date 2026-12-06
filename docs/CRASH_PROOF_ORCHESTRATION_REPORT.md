# Feature 5 – Crash-Proof Agent Orchestration

Status: implemented and tested with fakes (no real Docker, no real Gemini). Real-Docker smoke test: see "Not tested".

## What was already there (not rewritten)
`approvals` table (human approvals, expired/cancelled at restart), `recovery_ledger` (one execution per action per round), `ActionGate`
(in-memory tickets), `open_incidents_without_decisions()` + `resume_pending()` (analysis of incidents that never started),
`SimulationStore.mark_interrupted`. What was missing: nothing persisted *where a run was*, so a run killed mid-way was simply lost
(or, with a half-written action, unknowable).

## What was built
| Piece | File |
|---|---|
| Durable store: `orchestration_runs` (owner, lease, stage, status, resume counter, status history), `orchestration_checkpoints` (graph state + SHA-256 checksum), `recovery_actions` (action ledger with unique id), `service_locks` | `backend/app/durability/store.py` |
| Orchestrator mixin: checkpoint around every LangGraph node, run lease + heartbeat, `open_run` / `plan_resume`, reconciliation, resume watcher | `backend/app/agents/durable_nodes.py` |
| Graph wiring (every node durable, `START` routes to the resume stage, routers remembered so a resumed run knows what follows a finished node), recovery node with action ids/locks, `analyze()` = run lifecycle | `backend/app/agents/orchestrator.py` |
| Multi-fault: finished steps skipped, executed steps go straight to *their* verification, unknown outcome → no repeat | `backend/app/agents/multi_fault_nodes.py` |
| Executor: optional `action_id` (validated), duplicate ids are not executed again, `GET /actions/{id}` read-only lookup, audit column migrated in place | `recovery-executor/executor/{models,audit,app}.py` |
| `ExecutorClient.action_status`, `RecoveryAgent.run(action_id=)` | `backend/app/tools/executor_client.py`, `agents/recovery_agent.py` |
| Config: `durability:` section (lease_s, max_resumes, lock_ttl_s, reconcile_unknown), defaults apply to every system | `backend/app/schemas/system.py` |
| API: `/api/orchestration/{runs,summary,incidents/{id}}`, `POST /runs/{id}/reconcile` (approver token/local only) | `backend/app/api/orchestration.py` |
| Startup: approvals of runs still owned by a *live* other worker are not cancelled; resume watcher task | `backend/app/main.py`, `database/approvals.py` |
| Dashboard: run badge per incident, run card (stage, owner, history after restart, actions with ids, reconcile buttons), strip with counts/locks | `frontend/src/Orchestration.tsx`, `Incidents.tsx`, `LiveSystem.tsx`, `api.ts` |

## Behaviour per interruption point (`plan_resume`)
| Died during | After restart |
|---|---|
| Monitoring (incident opened, nothing analysed) | existing `resume_pending`: analysed from the start (tested) |
| Diagnosis / Planning / Safety / Verification | stage re-entered from its *enter* checkpoint; stages with an *exit* checkpoint are not repeated (router says what is next) |
| Simulation | re-entered (sandbox is disposable; leftovers cleaned at start) – re-entry covered by the generic path, no dedicated simulator test |
| Waiting for a human | old approval request cancelled and never reused; Safety runs again and asks again (tested, old id can no longer be approved) |
| Recovery in flight | action ledger + executor audit asked: **executed** → straight to verification; **executor never saw the id** → proven not applied, ledger claim given back, action runs once; **cannot be established** → `reconciliation_required`: read-only verification; healthy → closed *flagged* (`reconciled`), unhealthy → run held, nothing repeated, person decides via the dashboard/API |
| Multi-fault, between/inside steps | recovered faults skipped; executed steps only verified; unknown step → needs_attention + reconciliation |
| Corrupt/missing checkpoint | damaged rows skipped (checksum); none usable → restart at diagnosis, **but** if any action is on record the run is held for reconciliation instead of guessing |

## Idempotency & concurrency
* Action id `ACT-…` written to SQLite **before** the executor is called; partial unique index → the same action of the same round cannot be live twice; a failed / never-applied one can be retried.
* An unresolved (`executing`/`unknown`) action blocks **every** later action on that service (any incident, any round).
* Service lock per container (`service_locks`, TTL `lock_ttl_s`); an *expired* lock is only taken over if its holder left no unresolved action.
* Run ownership: unique index "one unfinished run per incident"; take-over is one `BEGIN IMMEDIATE` statement, so of several workers exactly one wins (tested with two competing workers).
* `max_resumes` (default 3) bounds take-overs; the next one finishes the run as `failed / resume_limit`. Recovery attempts remain bounded by `safety.max_recovery_attempts`.

## What is NOT claimed
* **No exactly-once guarantee for Docker.** What exists: id written before the call, executor refuses a repeated id, outcome of an unseen call is reconciled before anything else touches the service. A restart whose answer was lost *and* whose executor audit is unreadable stays `unknown` (human decision).
* "Never reached the executor" is concluded from the executor's own audit log; an HTTP request still in flight in the network at the moment of the take-over is theoretically possible (the lease/grace makes it very unlikely; not eliminated).
* A hard kill is detected only after the lease runs out (default 30 s); a clean shutdown marks the run interrupted at once.
* Checkpoints are written around nodes, not inside them: a stage that was half-way (e.g. a long Diagnosis) restarts at its beginning.
* Monitoring's streak counters are in memory; after a restart `confirm_checks` has to be reached again (delays detection, never causes a wrong action).

## Tests (`backend/tests/test_crash_proof.py`, 27 tests, all mock/fake – no Docker)
checkpoint save/load, checksum-damaged checkpoint, old database without the new tables, finished run bookkeeping, restart at diagnosis/planning/safety/verification (parametrised), no repeat of finished stages, restart while awaiting approval, crash after the action was applied (found in executor audit, restarted once), crash before the request left (proven, then executed once), unknown outcome with broken system (held, not repeated, blocks the service), unknown outcome with healthy system (closed, flagged), executor refuses duplicate action id, ledger idempotency/retry, service lock, expired-lock reconciliation, locked service refuses a second incident, two workers (one wins), resume limit, monitoring-opened incident picked up, multi-fault resume ×2, API incl. token protection, unchanged old flow.
Regression: full suite 488 passed (461 before this feature).

## Not tested / open
* Real-Docker kill-and-resume smoke test: **not run** (would require stopping the backend process mid-recovery on the demo stack; scheduled for the final experiment phase).
* No dedicated test for a crash *inside* the Counterfactual Simulator (generic stage re-entry only).
* Several backend **processes** on one SQLite file were simulated by several orchestrator objects on one file (same SQL, same locking); not with real OS processes.
