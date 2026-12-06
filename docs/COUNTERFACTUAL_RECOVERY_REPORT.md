# Counterfactual Recovery Simulator: development report

Date: 2026-12-04. Scope: one feature (recovery plans are tried in isolated, throw-away copies of the demo system before the real one is touched).
No benchmark, no real Gemini call, nothing committed or pushed. Statuses: **PASS**, **FAIL**, **BLOCKED**, **NOT TESTED**.

## 1. What existed before (and was kept)

Seven agents on a LangGraph graph (Orchestrator, Monitoring, Diagnosis, Planning, Safety, Recovery, Verification), rule-based Safety with risk levels and human
approval, the sandboxed recovery executor (the only code that restarts real containers), one-shot ledger, hypothesis testing, traces, memory, Chaos Lab, and the
finished Multi-Fault Intelligence (several independent faults per incident, per-step Safety/approval, per-fault verification, honest `FULLY/PARTIALLY_RECOVERED`).
**No new agent was added.** The simulator is a stage of the Orchestrator that uses the existing agents' code.

## 2. Architecture

```
planning / multi_planning --> simulation --> safety / multi_execute  (unchanged: real Safety review, risk, approval, ledger, executor, verification)
                              |
                              | 1. candidate plans            (from what Planning already produced: its alternatives; nothing invented)
                              | 2. Safety Agent, twice, separately per plan:  may it be SIMULATED?   could it be APPLIED for real?   -> rejected plans are never run
                              | 3. per plan, its OWN sandbox:  create -> reproduce the observed fault -> measure BEFORE -> apply the steps -> Verification Agent -> measure AFTER -> destroy
                              | 4. compare + rank + decide    -> apply_selected | stop_automatic | proceed_unsimulated
```

* **Reproduction without ground truth.** The simulator re-creates only what it can *read* from the real system with GET requests and the executor's read-only container
  query: a stopped container, or a service's own fault-configuration endpoint (`simulation.fault_state_path`). It never reads Chaos Lab ground truth. A failure it cannot
  observe (e.g. latency added on a network link, a failing service with no readable cause) is **not** claimed as reproduced: nothing reproducible -> `INCONCLUSIVE`;
  a part of the failure not reproducible -> the result is capped at `PARTIALLY_RECOVERED` and the service is listed under "not measured".
* **Verdict = measurement.** Each sandbox is judged by the same `VerificationAgent` code that judges the real system (health of every service + the real checkout transaction,
  status and latency, consecutive passes) pointed at the sandbox, plus client-side test transactions (error rate, p95) before and after. A value that could not be measured
  is `null` and listed in `not_measured`; there are no estimates anywhere.
* **Outcome per plan:** `RECOVERED` (every reproduced fault repaired AND sandbox transaction verified, nothing unreproducible), `PARTIALLY_RECOVERED`, `FAILED`,
  `INCONCLUSIVE`, `UNSUPPORTED`, `REJECTED` (Safety, not run), `ERROR`, `TIMEOUT`, `CANCELLED`.
* **Decision:** automatic action continues only with a plan that recovered the sandbox completely. Simulated but none good enough (failed / partial) -> `stop_automatic`
  (`needs_attention`, faults never `FULLY_RECOVERED`). Nothing could be simulated (no Docker, fault not reproducible, errors) -> per system `on_unsupported`:
  `proceed` (default: the unchanged pipeline runs and the report says it was **not** simulated) or `block`. Cancelled -> stop.
* **Ranking** (each criterion only breaks ties of the one before): simulation outcome, risk of the real intervention (the existing rule-based risk model), measured
  side effects, services interrupted (dependency graph), time to recovery, p95 afterwards, error rate afterwards. Every rank carries its reason.
* **Multi-fault:** candidate plan P1 is the ordered multi-step plan; further plans replace every step by the planner's next alternative. The sandbox gets all observed
  faults at once; after every step the simulator records which services became unhealthy (side effect) and whether the step changed another fault's service; per-fault
  `repaired` is judged on the fault's own services + its fault configuration. `RECOVERED` needs every fault repaired and the sandbox transaction verified; one repaired of two is `PARTIALLY_RECOVERED`.
  Two steps on one service in a plan, or a target another real recovery is busy with, are refused by Safety.
* **Nothing replaces the real checks.** After selection the existing Safety review (policies, evidence, risk, attempt limit), the human approval, the one-shot ledger and
  the recovery executor all run again, step by step, on the selected plan. A test asserts a winning simulated plan against a protected service is still refused.

## 3. Docker isolation

* `compose.sim.yaml`: its own compose project per plan (`fpsim-<8 hex>`), therefore its own network; **no `container_name`** (names cannot equal `demo-*`); no volumes;
  ports only on `127.0.0.1` and chosen by the backend; no Jaeger/Prometheus (real traces/metrics untouched); `mem_limit`, `cpus`, `pids_limit`; `pull_policy: never`
  (images are the already built demo images); label `faultproof.sim=true`; **no `faultproof.managed` label**, so the recovery executor refuses these containers.
* `simulation/runtime.py` is the only code that touches sandbox containers: project names must match `^fpsim-[0-9a-f]{8}$` (anything else, e.g. `faultproof`, is refused before any command),
  arguments are lists (no shell), the compose file must be inside the repository (`..` is refused by config validation and at runtime), only the verbs `up/stop/restart/down/ps` are used,
  and cleanup removes containers, network and volumes of that project only. There is no code path from the frontend to Docker.
* The sandbox copy of the system definition (`sandbox_system`) has every URL rewritten into the sandbox; a service without a sandbox endpoint gets **no URL at all**,
  Prometheus/tracing/monitoring are removed, so nothing run against it can reach the real system.
* Limits: `max_candidates` (3), `max_parallel` (1 sandbox at a time, all incidents together), `plan_timeout_s`, `total_timeout_s`, `recovery_timeout_s`, `startup_timeout_s`.
  Timeout, cancel (API), error and task cancellation all end in `destroy` (shielded); a backend start removes `fpsim-*` leftovers of a killed process and closes reports that were "running".
* The API exposes reports, status and a **cancel** switch (local machine or approver token); it cannot start a sandbox, choose a plan or run a command.

## 4. Files

Added: `backend/app/simulation/{__init__,models,runtime,candidates,compare,simulator}.py`, `backend/app/agents/simulation_nodes.py`, `backend/app/database/simulations.py`,
`backend/app/api/simulation.py`, `compose.sim.yaml`, `frontend/src/Simulation.tsx`, `backend/tests/test_simulation.py`, `scripts/simulation_docker_test.py`, this report.
Changed: `schemas/system.py` (`simulation:` section), `agents/orchestrator.py` (stage, state fields, wiring), `agents/safety_agent.py` (`review_plan`: two separate verdicts),
`api/routes.py`, `main.py` (simulator wiring, startup sweep), `systems/commerce.yaml` (`simulation:` enabled; the notification system has none and is therefore never simulated),
recovery executor (`/containers/{name}` additionally reports `running`, read only, omitted when unknown), `tools/executor_client.py`, `frontend/src/{api.ts,Incidents.tsx}`,
`scripts/chaos_lab_integration_test.py` (prints simulation reports, checks cleanup), README.

API: `GET /api/incidents/{id}/simulations` (reports + the real outcome of the same round), `GET /api/simulation/status`, `POST /api/incidents/{id}/simulation/cancel`.
Storage: a new table `simulations` (own `CREATE IF NOT EXISTS`, JSON report); no change to existing tables.

## 5. Frontend

Incident detail gets a "Counterfactual recovery simulation" card (below the fault cards, same styling): the detected fault(s), what was reproduced, one card per plan (status, Safety verdict
with reasons, error rate and p95 before -> after, recovery time, risk, services interrupted, per-step results, side effects, per-fault repaired badges, Verification Agent summary, what was not measured,
sandbox name and whether it was removed), the ranking with reasons, the selected plan and why, and the REAL result (second Safety decision, risk, recovery, verification, overall state).
A running simulation shows "simulating…" and a cancel button. Everything comes from stored backend data; nothing is sample data. `npm run build` and `npm run lint`: PASS.

## 6. Tests

| # | Check | Result | Kind |
|---|---|---|---|
| 1 | Successful simulation: measured before/after, verified, sandbox removed | **PASS** | fakes |
| 1b | Real system only ever receives GET requests; its state is unchanged; sandbox definition has no real URL | **PASS** | fakes |
| 2 | Failed simulation (wrong plan) -> `FAILED`, `stop_automatic` | **PASS** | fakes |
| 3 | Two/three alternatives compared; ranking and reasons; unmeasured values sort last, never estimated | **PASS** | fakes |
| 4 | Multi-fault: both repaired -> `RECOVERED`; side effect of a step on the other fault reported | **PASS** | fakes |
| 5 | One of two faults repaired -> `PARTIALLY_RECOVERED`, `stop_automatic`, never full | **PASS** | fakes |
| 6 | Unsafe plans (unknown container, disallowed action) rejected, never simulated; all-unsafe -> stop | **PASS** | fakes |
| 7 | Error while creating the sandbox -> `ERROR`, cleaned up, `proceed_unsimulated` / `stop_automatic` per config | **PASS** | fakes |
| 8 | Plan timeout, total budget, cancel via API, task cancellation: sandbox always removed; leftover sweep | **PASS** | fakes |
| 9 | Overlapping steps on one service refused; busy real target refused for real application | **PASS** | fakes |
| - | Not reproducible fault -> `INCONCLUSIVE` (no sandbox claimed success); partly reproducible -> capped at partial; no Docker -> `UNSUPPORTED`; healthy real system -> nothing to simulate | **PASS** | fakes |
| - | Runtime refuses non-`fpsim-*` project names and compose files outside the repo; `compose.sim.yaml` has no container_name / managed label / volumes / non-loopback ports | **PASS** | no Docker needed |
| - | Orchestrator: selected plan replaces the planner's first choice before the real Safety review; stop -> nothing executed, faults `needs_attention`; protected target still refused after a winning simulation; disabled / proceed -> earlier pipeline unchanged | **PASS** | fakes |
| 10 | Regression: all 350 earlier tests (single fault, multi-fault, executor, chaos lab, ...) unmodified | **PASS** | fakes |
| | Backend suite total: 382 tests (350 earlier + 32 new) | **PASS** | |
| | `scripts/simulation_docker_test.py`, REAL Docker, no LLM: order errors with wrong plan / restart / rollback / unsafe plan (statuses FAILED / RECOVERED / RECOVERED / REJECTED, rollback chosen, measured error rate 100 % -> 0 %); redis stopped + order errors with a partial and a complete plan (PARTIALLY_RECOVERED / RECOVERED, complete one selected); cancel during sandbox start; the REAL order fault and the REAL stopped redis were still in place afterwards; no `fpsim` container or network left | **PASS** | real containers |
| | End to end through the backend, mock LLM, real Docker: `order_error_injection` -> simulation RECOVERED -> real Safety approved -> executed -> verified, `recovered`; `multi_two_service_crashes` -> simulation of the 2-step plan RECOVERED -> real execution, F1+F2 `FULLY_RECOVERED`; system clean, no sandbox left | **PASS** | real containers |
| | `npm run build`, `npm run lint` | **PASS** | |
| | Real Gemini; final benchmark / ablation | **NOT TESTED** (excluded on purpose) | |
| | Simulation of a notification-system incident | **NOT TESTED**: that system has no sandbox definition, so it is never simulated (by design) | |
| | Dashboard in a browser (visual check) | **NOT TESTED**: build and lint only | |

Failed tests: none in the final runs. During development: one assertion in my own new test (a healthy real system) and one config pattern that allowed `..` in `compose_file`
were found by the tests and fixed (the pattern now rejects path escapes; a plan no longer starts a sandbox when there is nothing to reproduce).

## 7. Measured cost (real Docker, this machine)

A sandbox start plus reproduction takes about 10 s; a recovering plan ~15-20 s, a plan that does not recover ~45 s (it waits `recovery_timeout_s`, now 20 s).
Three plans: ~80 s. Planning to real action therefore takes longer with simulation enabled (the real fault persists meanwhile, by design: that is the cost of testing before acting).
Per system this is bounded by `max_candidates`, `plan_timeout_s` and `total_timeout_s`, or switched off with `simulation.enabled: false`.

## 8. Honest limitations

* The mock LLM returns one acting option per fault, so the end-to-end runs simulated one candidate; the *comparison* of several candidates is verified by the fake-world tests and by the Docker script with hand-written candidates, not yet by an LLM-planned multi-option run.
* Only what is observable is reproduced. In particular a Toxiproxy network fault is invisible to the simulator: such an incident is `INCONCLUSIVE` (or capped at partial when another fault is reproducible). A simulated `RECOVERED` therefore means "everything that could be observed was repaired", not a guarantee about hidden causes.
* The sandbox starts from freshly started demo images with empty stateless datastores; that is a safe, repeatable baseline, but production-like data is not copied.
* The simulation is serialised (one sandbox at a time); concurrent incidents queue.
* `restart` of a service clears its in-memory fault configuration in the demo apps, so in the sandbox a restart and a config rollback of the same faulty service both recover; the ranking then prefers the lower-risk rollback. A system whose faults survive restarts would be modelled by its own definition.
* The Chaos Lab's time-to-recover now includes the simulation time.

## 9. May the next feature start?

Yes. Nothing failed in the final runs and the earlier features are unchanged (all earlier tests pass unmodified, the multi-fault Docker scenario still recovers fully). Recommended before the final benchmark:
one real-Gemini run with several planner options per fault, and a look at the new dashboard card in a browser.
