# Multi-Fault Intelligence: development report

Date: 2026-12-03. Scope: one feature (several independent or cascading faults in one incident). No final benchmark was run, no
real Gemini call was made, nothing was committed or pushed. Statuses: **PASS** (run, no problem), **FAIL**, **BLOCKED**, **NOT TESTED**.

## 1. What existed before (and was kept)

Seven agents on a LangGraph graph, Gemini + mock LLM layer, rule-based Safety with risk levels and human approval, the sandboxed recovery
executor, one-shot ledger, hypothesis testing, traces, incident memory, Chaos Lab, ablation infrastructure, `double_fault_redis_and_order.yaml`.

Single-cause assumptions found in the code: `IncidentState.proposed_action / recovery_status / verification_status / safety_decision` (one
value per incident); one linear Diagnosis → Planning → Safety → Recovery → Verification run with one plan; Verification only checked the end-to-end
transaction (a repaired Redis plus a broken order service looked half-green); Monitoring kept one open incident and merged services without ever
triggering a new analysis; the Chaos Lab reported one outcome and its cleanup was invisible next to the agents' work.

## 2. Architecture

```
Monitoring --(one open incident per system; new/persisting failures -> bounded re-analysis)--> Orchestrator
diagnosis --> fault analysis (no LLM) --> 1 root cause, no history : unchanged single-fault path
                                          2+ root causes (or multi history): multi_planning -> multi_execute -> multi_verify
multi_planning : one planning answer per fault -> ordered, deduplicated steps (recovery_plan.py)
multi_execute  : per step, strictly sequential: Safety(+risk) -> human approval if risky -> ledger/busy check -> recovery executor -> per-fault verification
multi_verify   : end-to-end check -> FULLY / PARTIALLY_RECOVERED / FAILED / NEEDS_ATTENTION / INCONCLUSIVE -> retry gate (bounded) or END
```

* **No new agent.** Same seven agents; new modules: `agents/fault_analysis.py`, `agents/recovery_plan.py`, `agents/multi_fault_nodes.py` (graph nodes as a mixin),
  `verify_fault` in `verification_agent.py`.
* **Separating causes** (heuristic over evidence, generic, no service names, no ground truth): a root cause is an anomalous service with nothing failing below it
  or one with an *own-origin signal* (an error it logged that is not a reaction to a dependency, or a health endpoint that does not answer). Victims attach to
  the roots below them (a shared victim to several); old logs are ignored; the model's omissions are filled in from evidence and labelled; every failing service
  gets a read-only health test so a crashed service without logs is still found; "what fails now" is re-evaluated with a short (15 s) metric window.
* **Per-fault state** `FaultState` (id, root cause, victims, evidence/contradicting, action, rationale, expected impact, dependencies, risk, safety, recovery,
  verification, attempts, notes) + `recovery_state` + `service_first_seen` on the incident.
* **Safety**: every step reviewed alone (own risk, own approval, new risk factor "interrupts another unrepaired fault"); attempts bounded
  (`max_recovery_attempts` + 1 per extra fault); a step is skipped if its prerequisite was not carried out; a fault with no recovery after its attempts goes to a person; no parallel
  recoveries; the same action cannot run twice (ledger) or on a busy target; all actions only through the recovery executor.
* **Verification** per fault on its own services (shared victims are left to the end-to-end check), then the real transaction. `FULLY_RECOVERED` needs both.
* **Chaos Lab**: staggered faults (`delay_s`), `fault_active` on the driver, report fields `agents_recovered`, `cleanup_repaired`, `recovery_state`, per-fault list;
  faults still active when cleanup began are *never* counted as agent recovery; a verdict only counts if it came after the last injection.

## 3. Files

Added: `backend/app/agents/{fault_analysis,recovery_plan,multi_fault_nodes}.py`, `backend/tests/test_multi_fault.py`, `experiments/lab_scenarios/multi_*.yaml` (7 files),
`frontend/src/{Faults.tsx,faultState.ts}`, this report.
Changed: `schemas/{incident,analysis,system}.py`, `database/{schema.sql,incidents.py}`, `agents/{orchestrator,diagnosis_agent,hypothesis_validator,planning_agent,safety_agent,risk,verification_agent,monitoring_agent}.py`,
`chaos/{models,driver,lab}.py`, `main.py`, `systems/{commerce,notification}.yaml` (`multi_fault: true`, `max_faults`, `max_reanalysis`), `scripts/chaos_lab_integration_test.py`,
`backend/tests/test_chaos_lab.py`, `frontend/src/{api.ts,Incidents.tsx,LiveSystem.tsx,Timeline.tsx,ChaosLab.tsx,outcome.ts}`, README.

## 4. Database and API

* `incidents` gains `faults` (JSON), `recovery_state`, `service_first_seen` (JSON) via `ALTER TABLE` for existing databases (tested with a pre-feature database: rows and the
  legacy single-action fields survive). Legacy fields still mirror the run: `proposed_action` = first step, `recovery_status` = executed/failed, `verification_status` = passed only when fully recovered.
* API: no new endpoint is needed; `GET /api/incidents[/{id}]` now carries `faults`, `recovery_state`, `service_first_seen`; decisions carry per-step safety/verification with `fault_ids` and
  `scope` (`fault` / `end_to_end`); `GET /api/chaos/experiments/{id}` carries the new report fields.
* New config (per system, YAML): `analysis.multi_fault`, `analysis.max_faults`, `analysis.max_reanalysis`. Off by default in the schema; on in both demo systems.

## 5. Scenarios (isolated demo system only; containers/URLs are validated against the system definition)

`double_fault_redis_and_order` (kept), `multi_inventory_latency_order_errors`, `multi_two_service_crashes`, `multi_cascade_single_root`, `multi_partial_redis_and_network` (needs Toxiproxy),
`multi_success_and_failed_action` (needs Toxiproxy), `multi_duplicate_alarm_order`, `multi_staggered_redis_then_order`.

## 6. Frontend

Incident detail: a fault card per root cause (evidence, victims, action, rationale, impact, risk, safety/recovery/verification, attempts, notes) with a Fully/Partially/… badge and
"first seen failing" times; the timeline shows the multi-step plan, per-step safety and per-fault verification; Live system shows "N active faults of M"; approvals already show per step;
Chaos Lab report shows each fault, "recovered by the agents", and a warning when the lab's cleanup repaired something. Everything reads stored backend state; no sample data.

## 7. Tests

| Check | Result | Kind |
|---|---|---|
| Backend suite: 350 tests (after the section 11 fix) | **PASS** | fakes only (no Docker/network/real LLM) |
| of which new multi-fault tests (separation, cascade, two independent causes, shared victim, stale log, passive logs, health-unreachable cause, identity across rounds, notification system, aggregation table, plan ordering/dedupe, unplannable fault, full recovery, partial recovery, all-failed bounded, second action rejected by Safety, prerequisite not carried out, per-step human approval, concurrent analyses, busy target, model refuses a fault, model down, single-fault unchanged, feature off, SQLite round-trip, old-database migration, first-seen kept, duplicate alarms, bounded re-analysis, returning failure after "recovered") | **PASS** | fakes |
| Chaos Lab additions (cleanup vs agents, staggered injection, stale verdict, scenario validity/isolation, network scenarios unavailable without Toxiproxy) | **PASS** | fakes |
| `npm run build` / `npm run lint` | **PASS** (no warnings, largest chunk 383 kB) | |
| Gemini unavailable | **PASS** (fake unavailable model: rule-based fallback separates the faults, planning fails, nothing executed) | fake |
| Real Docker, mock LLM: Redis + order errors | **PASS**: 2 faults, both repaired and verified, `FULLY_RECOVERED`, `agents_recovered=true` | real containers |
| Real Docker: two independent crashes (Redis, order) | **PASS**: 2 faults, `FULLY_RECOVERED` | real |
| Real Docker: Redis, then order errors 40 s later | **PASS** (after fixes below): F1 + F2 `FULLY_RECOVERED` via a bounded second analysis | real |
| Real Docker: cascade from one cause | **PASS**: one fault, no invented extra cause | real |
| Real Docker: inventory latency + order errors | **PASS with a limitation**: fully recovered, but treated as one cause first and repaired over two rounds (the second fault was not separated up front) | real |
| `multi_partial_redis_and_network` (real Docker + Toxiproxy, mock LLM) | **PASS** (see section 11): Redis repaired and verified, outcome `PARTIALLY_RECOVERED`, the lab removed the toxic and reported it | real |
| `multi_success_and_failed_action` (real Docker + Toxiproxy, mock LLM) | **PASS with a limitation** (section 11): order repaired, toxic not removable, honest non-recovery `recovery_failed`; faults were not separated | real |
| Real Gemini | **NOT TESTED** | |
| Human approval on Docker (approve one step, reject the other) | **PASS** (section 11) | real |
| `multi_inventory_latency_order_errors` after the fix in section 11 | **PASS**: `recovered`, `agents_recovered=true` (before the fix: `recovery_failed`) | real |
| Final benchmark / ablation with multi-fault | **NOT TESTED** (excluded on purpose) | |

Problems the real runs exposed and that were fixed (each with a test): a shared victim (gateway) made a correct Redis repair look failed and caused a needless second restart; a crashed
service with no logs was not recognised as a cause of its own; the single-ranking "inconclusive" flag blocked a legitimate second repair; a second cause behind an already-failing victim never
triggered a new analysis; the lab accepted a verdict reached before the second fault existed; a round that did nothing could loop forever (graph recursion).

## 8. Honest limitations

* Fault separation is a heuristic: a second fault that leaves no own-origin signal (no distinct log, no unreachable health endpoint) can still be missed and is then handled in a later round.
* In the latency + errors scenario the two faults were repaired successfully but not separated in the first analysis.
* A first analysis that saw one cause is turned into F1 only when a re-analysis starts.
* Per-fault verification depends on Prometheus (15 s window) and health endpoints; a service with neither is `inconclusive`.
* Confidence values of the model are not used as probabilities; hypothesis scores remain heuristic.

## 9. Compatibility with single-fault behaviour

With one root cause (or `multi_fault: false`) the old pipeline and decision sequence run unchanged (asserted: `diagnosis, planning, safety, recovery, verification, orchestrator`, no faults stored).
The pre-existing tests all pass unmodified except for additions. The hypothesis flag "inconclusive" is only suppressed when several faults were found (judged per fault instead).

## 11. Follow-up run (2026-12-04): Toxiproxy scenarios, Docker approval, second root cause

All runs: real Docker (`compose.yaml` + `compose.chaos.yaml`), mock LLM, no Gemini, no benchmark.

**Problem found and fixed (inventory latency + order errors, reproducible 3 of 3 before the fix).** Order's 100 % errors stop it from calling inventory, so
the slow inventory is invisible. Round 1 repaired inventory (stale log), the order errors remained, and round 2 named inventory again (the model only saw the stale
`chaos_enabled` log; the fault analysis saw one failing service and returned early), so the second attempt was wasted and the run ended `recovery_failed`.
Fix (`diagnosis_agent._separate_faults`): after an earlier round already acted on the incident (`proposed_action` set; the retry gate resets only the status fields),
a failing root the model did not name is added as a fault/candidate instead of being ignored. Without a prior action nothing changes (asserted).
New test `test_after_a_failed_repair_a_remaining_failing_service_the_model_did_not_name_becomes_a_fault`. Re-run: `recovered`, `agents_recovered=true`, system clean.
(The first attempt of the fix used `recovery_status`, which the retry gate resets to `not_started`; the real run showed this and it was corrected.)

**`multi_partial_redis_and_network`: PASS.** F1 Redis restarted and verified; the toxic cannot be removed by any agent action; incident `PARTIALLY_RECOVERED`,
`agents_recovered=false`, `cleanup_repaired=['network inventory: latency 1500ms']`, system clean afterwards. It needs about 5 minutes (the earlier 300 s limit was too short, not a failure).
Limitation: the toxic delays the link, not the inventory service's own p95, so the slow *callers* (order, gateway) were treated as faults F2/F3 and restarted without effect (bounded by the attempt limit).

**`multi_success_and_failed_action`: PASS with a limitation.** Order errors were repaired (restart; verification then only complained about 1.5 s latency); the toxic remained. Outcome `recovery_failed`
(honest, system not healthy by the agents' doing), no faults list: the network fault is not visible as an anomaly of any service, so it was never separated, and round 2 restarted order once more for nothing.
The lab removed the toxic itself and said so. A network fault between healthy services is not attributable by service-level evidence; Traces could help (not implemented here).

**Docker human approval: PASS** (`scripts/multi_fault_approval_docker_test.py`, systems copy with `auto_approve_up_to: low`, `multi_two_service_crashes`): two requests, one after the other (never two pending),
first approved through the real approval API (Redis restarted, verified, F1 `recovered`), second rejected (order NOT restarted, F2 `needs_attention`, note "human approval: rejected"),
incident `PARTIALLY_RECOVERED`, `agents_recovered=false`, the lab's cleanup restarted order and said so, system healthy. Approval records: one `approved`, one `rejected`.
"Approve both" and timeout are covered by the fake tests only.

Scripts: `chaos_lab_integration_test.py` got expected outcomes for the three scenarios; new `multi_fault_approval_docker_test.py`. Docker Desktop had to be restarted for the run (it was stopped); nothing else changed in the stack.

Still NOT TESTED: real Gemini, final benchmark/ablation, approval timeout/approve-both on Docker, `multi_staggered`/`multi_duplicate_alarm` re-run after the fix (their unit tests pass).

## 10. May the next feature start?

Yes, with the limitations above and in section 11 in mind. Not blocking: nothing failed in the final runs. Recommended before the final benchmark: run the two Toxiproxy multi-fault scenarios and one real-Gemini
multi-fault run.
