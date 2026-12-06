# Intelligent Recovery Strategy Selection – report

Labels: **PASS**, **FAIL**, **BLOCKED**, **NOT TESTED**. Everything below ran with the mock model and fake Docker/HTTP; no real Gemini call, no real Docker run, no benchmark.

## 1. What existed before (investigation)
* Planning returned up to 6 options and **the first one was always taken** (`options[0]`); the only reordering was an incident-memory warning.
* Alternatives were used only by the Counterfactual Simulator (when enabled): its own ranking (`simulation/compare.py`) picked the plan, with no link to evidence quality, history or permissions.
* Without the simulator, alternatives were never used. After a failed verification the retry gate started a new round whose planner could **propose the very same failed action again**; only a `previous_attempt_failed` risk point was added.
* No limit on total recovery time; no explicit comparison shown to the user or the approver; "simulated success" and "verified on the real system" were not stored separately.
* Already fine and kept: Safety Agent, risk model, ActionGate, human approval, executor allow-list, idempotency ledger, Multi-Fault state, simulator.

## 2. Added / changed
| Area | What | File |
|---|---|---|
| Strategy model + selector | `Strategy`/`StrategySet`: plan id, incident, target, steps, expected impact, preconditions, risk, affected services, required permissions, rollback, evidence ids, history, simulation result, real outcome, elimination reasons, score parts | `agents/strategy.py` |
| Hard elimination (before scoring) | `policy` (not allowed/protected/not a candidate/unknown container/unacceptable risk/busy target/overlapping steps), `adaptive` (same action already failed, diagnosis unchanged), `simulation` (FAILED/REJECTED) | `agents/strategy.py` |
| Score | 8 weighted criteria (simulation, risk, blast radius, evidence quality, history, current health, recovery time, reversibility); weights in `systems/*.yaml: strategy.weights`; unmeasured = neutral and says so; documented as a comparison, not a probability | `schemas/system.py`, `agents/strategy.py` |
| Orchestrator | single fault: ranked options replace "first option"; eliminated ones dropped; nothing left → `needs_attention` (adaptive/simulation) or handed to the Safety Agent which refuses and records (policy) | `agents/orchestrator.py`, `agents/strategy_nodes.py` |
| Simulation integration | measurements fold into the ranking; only a plan whose own simulation RECOVERED can proceed (unchanged rule), among them the comparison decides; simulation never replaces Safety | `agents/simulation_nodes.py`, `strategy_nodes.fold_simulation` |
| Adaptive fallback | failed verification stores the **real** outcome apart from the simulation; next round does not repeat that action unless the diagnosis changed; the new choice passes Safety/approval again; total-time limit (`strategy.max_total_recovery_s`) added to the retry gate; attempt limit unchanged | `database/strategies.py`, `orchestrator.py` |
| Multi-fault | whole-plan alternatives (`multi_fault_candidates`) compared; overlapping steps and plans interrupting another unrepaired fault are penalised/eliminated; per-step real outcome recorded; fault repair stays per fault | `multi_fault_nodes.py` |
| Memory | similar incidents add a small, capped hint (unconfirmed counts half, different root cause ignored, shown with differences); a past success never makes a forbidden action acceptable | `agents/strategy.py` |
| Human approval | the approval request now carries the rationale, alternatives, scores, risk, simulation result, side effects and interrupted services; approver UI shows them | `orchestrator.py`, `Approvals.tsx` |
| API / UI | `GET /api/incidents/{id}/strategies`; "Recovery strategy comparison" panel on the incident page (real data only) | `api/strategy.py`, `Strategy.tsx`, `api.ts`, `Incidents.tsx` |

Selection runs inside the Planning/Orchestrator stages (still seven agents). A crash in the selector falls back to the planner's order; it can never approve anything.

## 3. Deliberate behaviour changes to existing tests
Three existing tests encoded the old behaviour and were adapted, not weakened, and the old path stays reachable with `strategy.enabled: false`:
* `test_recovery_pipeline::test_retries_are_bounded_by_the_recovery_attempt_limit` and the two `test_simulation` tests that simulate a planner alternative on a non-candidate / protected service now run with selection switched off (they test the attempt limit and the simulator↔Safety relation in isolation). With selection on, the same situations are covered by `test_strategy.py` (repeat refused → NEEDS_ATTENTION; forbidden alternative eliminated before simulation).
* `test_ai_resilience::test_a_recovery_is_never_called_successful_without_verification` was NOT changed: after a failed verification the stored `verification_status` stays `failed` when the next round has nothing safe left.

## 4. Tests
| Requirement | Test(s) in `backend/tests/test_strategy.py` | Result |
|---|---|---|
| 1 several valid strategies | `test_several_valid_strategies_carry_everything_needed_to_decide`, duplicate/no_action | PASS |
| 2 risky/forbidden eliminated | protected, wrong target/unknown/unallowed, busy/overlap, weights vs hard rule | PASS |
| 3 fall back to a safe alternative | `test_a_failed_plan_is_not_repeated_and_the_next_safe_alternative_is_tried` (pipeline) | PASS |
| 4 no safe option left | `test_no_safe_alternative_left_stops_with_needs_attention...` | PASS |
| 5 simulation affects ranking | `test_simulation_results_change_the_ranking` | PASS |
| 6 failed / inconclusive simulation | failed eliminates, inconclusive neutral and labelled, all failed → NEEDS_ATTENTION | PASS |
| 7 memory | success raises slightly (capped), failure lowers, unconfirmed/different cause, never legalises a forbidden action | PASS |
| 8 multi-fault ranking | independent steps, overlapping plan loses, interrupting another fault is a risk factor | PASS |
| 9 overlapping actions | busy target, same service twice | PASS |
| 10 human approval | approver sees rationale/alternatives; denial runs nothing; approved action is the one executed | PASS |
| 11 Safety bypass | model claims "pre-approved": policy-eliminated, Safety refuses, nothing restarted; gate refuses without Safety ticket | PASS |
| 12 duplicate recovery | failed action restarted exactly once; ActionGate/ledger tests (earlier features) | PASS |
| 13 old single-fault flows | full backend suite **461 passed** (435 before) | PASS |
| 14 frontend | `tsc -b`, `npm run build`, `npm run lint` | PASS |

Also: API endpoint test, switched-off selection test, total-time-limit test, "simulation success is not recovery" test. All **mock/fake** tests. **Real Gemini, real Docker, real Toxiproxy runs of this feature: NOT TESTED** (not requested yet).

## 5. Failed tests and remaining problems
* No failing test in the final run.
* Limits: the comparison score is a heuristic (weights are defaults, not tuned or validated); "new evidence" for repeating a failed action is defined strictly as *a changed diagnosis (root-cause set)* – new log lines alone do not count; a multi-fault round that fails keeps the existing per-fault attempt limits (the failed-action ledger is applied when the next plan is built); evidence quality uses the number of cited evidence ids and rank, since the incident record does not store the model's confidence.
* The model's own option order only matters as a tie-break (rank by score, then risk, then planner order via plan id).

## 6. Does anything block the next feature?
No. There is no FAIL or BLOCKED item. The open points above are NOT TESTED on real Gemini/Docker, to be covered in the final experiments.
