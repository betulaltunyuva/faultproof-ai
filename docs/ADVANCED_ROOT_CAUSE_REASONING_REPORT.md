# Feature 9 – Advanced Root Cause Reasoning

Mock model and synthetic evidence for the automatic tests; real Docker runs (isolated file-processing stack, **mock LLM**) as smoke tests. No real Gemini call was made and no benchmark was run. No API key is shown anywhere. Nothing was committed.

## 1. What already existed (kept, not rewritten)
Seven agents on LangGraph; NetworkX dependency analysis; evidence-based hypothesis testing (read-only probes, explicit scoring, INCONCLUSIVE); multi-fault separation (`fault_analysis.py`); async failure intelligence (Feature 8); incident memory; security (untrusted-text sanitizing, citation checks); durable runs; SLO verification.

## 2. Phase 0 – Feature 8 defects fixed
### 2.1 `recovery_state=PARTIALLY_RECOVERED` with `verification=not_started` while the verification said FULLY_RECOVERED
**Cause (reproduced twice on the real stack, and in a unit test).** After a verified recovery the monitor saw a new symptom and `reanalyze_if_new` analysed the incident again. That second round executed nothing, so no end-to-end check ran. `aggregate_recovery` treated "no check" as "not fully recovered" and wrote `PARTIALLY_RECOVERED` over the `FULLY_RECOVERED` the first round had measured. The new round also reset the incident-level verification to `not_started`, and the last orchestrator decision (which Chaos Lab reads as the outcome) said `partially_recovered`.

**Fix.**
- `backend/app/agents/state_reconcile.py` is the single place that decides the overall state. It follows the *newest real end-to-end verification* and the fault list. "No check was made" is neither a failure nor a success. It is pure, so it also repairs older records **when they are read** (`GET /api/incidents`, `GET /api/incidents/{id}`, the Chaos Lab report). Reading never rewrites the stored record, and `state_reconciled` says why the shown state differs.
- `multi_fault_nodes._multi_verify_node`: a round that executed nothing but where every fault is already recovered now looks at the system as it is (a fresh end-to-end check, recorded with the reason) instead of assuming.
- The frontend shows the reconciliation note.

### 2.2 The unexplained `partially_recovered` stalled run
It was the same defect: the run where the lab read the final decision of the no-op second round ended `partially_recovered`; in runs where the lab read earlier it ended `recovered`. It was reproduced (1 of 2 runs before the fix) and **after the fix all 6 later runs (5 stalled, 1 crash) ended FULLY_RECOVERED / passed** (section 7).
- For the future, every final orchestrator decision now records `round_facts` (did the round execute an action, `multi_state`, `verification_state`, the outcome state, the number of earlier analyses), and a re-check verification carries its `reason`. A surprising result can now be explained from the incident record alone.

## 3. New RCA mechanisms (`backend/app/rca/`)
| Module | Purpose |
|---|---|
| `temporal.py` – `analyze_temporal` | Onset (first anomaly) per service from log, trace and async-condition timestamps; the monitor's first sighting as a *coarse* fallback. Relation `before / after / simultaneous / unknown` with a tolerance (5 s; 3x for coarse sources). Missing, invalid, future (clock skew) and stale timestamps are reported and never used for ordering. |
| `causal.py` – `classify_causes` | Roles: `root_cause`, `independent_failure`, `cascading_failure`, `symptom`, `correlated_event`, `unknown`. Built on `analyze_faults` (graph + evidence). |
| `quality.py` – `assess_quality` | Measured evidence quality per hypothesis, with fixed thresholds. |
| `feedback.py` | Verification outcomes of earlier rounds as feedback evidence. |
| `report.py` | The reasoning record of one diagnosis, its history across rounds, the evidence fingerprint. |
| `api/rca.py` | `GET /api/incidents/{id}/rca` (`available: false` instead of invented data). |

### 3.1 Roles – time is a hint, never the cause
- `root_cause` / `independent_failure`: the service has evidence **of its own** (non-routine own error, failed health probe, measured async condition, or a caller's `dependency_up` reporting it down). One such cause = root cause; several without a cause-effect path = independent failures.
- `cascading_failure`: a failing dependency explains it **and** evidence of its own ties it to it. `symptom`: only the graph explains it.
- `correlated_event`: fails at the same time as a cause, has no evidence of its own and no dependency path to it – causality is not shown.
- `unknown`: no evidence of its own names it (INCONCLUSIVE for that service). A service that still fails after its supposed cause was repaired and verified is also `unknown` (a cause of its own is not excluded).
- The order of onsets only adds a supporting note (“db showed its anomaly 20 s before worker”) or a **contradicting** note (“api showed its anomaly 30 s BEFORE db: the order does not fit a cascade”). A service that failed first is never promoted for that reason.

### 3.2 Evidence quality
Score = 0.40·independence + 0.25·trust + 0.20·freshness + 0.15·directness − contradictions (0.15 each, max 0.30).
- Independence counts **source families**, not records: five records of one service log are one source (`log:<service>`); all Prometheus series of a service are one source; a probe is one; traces are one. Repeated identical text counts once.
- Memory (incident memory) and recovery feedback are **priors / outcomes, not observations of the fault**: listed, never counted.
- The model's confidence is **not an input** (`model_claim_used: false`); the ranking keeps its pre-existing 20 % blend, but the quality verdict and the INCONCLUSIVE gate never use it, and the UI says so.
- Verdicts (thresholds per system: `analysis.quality_sufficient` 0.55, `analysis.quality_weak` 0.30): `sufficient` (score ≥ 0.55 and ≥ 2 independent sources, or one direct, platform-measured source), `weak`, `insufficient`. **Insufficient evidence for the leading hypothesis makes the diagnosis INCONCLUSIVE** (`quality_gate`), and that flows through the existing `diagnosis_inconclusive` to the Safety Agent, which refuses automatic actions on it.

### 3.3 Self-correcting diagnosis (bounded)
`HypothesisValidator.validate` now records every re-ranking step: the model's first ranking (round 0), the ranking after weighing the evidence (round 1), and each read-only test round (tests run, evidence added, whether the leader changed and **why**). `initial_top`, `final_top`, `change_reason` are separate fields. The loop stays bounded by `max_hypothesis_rounds` and stops as soon as no allowed test can add evidence. Across analysis rounds `rca_state.history` keeps the first and the corrected diagnosis side by side with the reason of the change (new evidence, or an action that did not help). It is never overwritten; a later "healthy" analysis keeps the earlier detailed record (`merge_rca`, with a `later_check` note).
- **No repeated question.** `evidence_fingerprint` (the set of evidence ids and trust levels; the jitter of a number inside a metric text does not count). The orchestrator hands the diagnoses of earlier rounds to the agent; with an identical fingerprint the model is not asked again (`source: reused`). The reused result still passes citation / integrity checks and the validator.

### 3.4 Recovery feedback
`extract_feedback` joins each executed action with the newest end-to-end verification of the same round and turns it into evidence of kind `feedback`:
- **not fixed**: the hypothesis is *questioned* (−0.10 per attempt, capped at −0.20), never refuted; caveat: the action may have been insufficient or too early, or another fault may hide behind it. The alternatives stay in the ranking.
- **fixed**: at most +0.05 and labelled "consistent, not proof" (the system may have recovered by itself).
- **not applied**: says nothing about the diagnosis.
- Neither counts as an independent source (see 3.2). Victims that still fail after their cause was repaired and verified are re-labelled `unknown`.

### 3.5 Multi-fault and async integration
- Roles are computed from the same fault analysis as Multi-Fault; several independent causes get **separate** evidence ids and quality records; the cascade group lists a root and its victims; the re-analysis after a partial recovery recomputes everything from the current evidence and feedback.
- Async: `worker_stalled` and `queue_unreachable` stay different causes (a stalled worker is a `root_cause`; with an unreachable queue the queue is the root and the worker a victim, not blamed). Async conditions now carry the time they began (heartbeat age / age of the oldest waiting job), so they appear on the timeline; services named only by measurements are part of the analysis. `/health` is never the only basis.
- Planning receives `causal_roles`, `evidence_quality`, `diagnosis_verdict` and an instruction not to act on symptoms / correlated / unknown services. Safety is unchanged and still decides independently. Recovery and Verification were not touched (apart from the Phase 0 fix in the multi-fault verify node).
- Prompt-injection defences are unchanged; the new modules read only metadata (ids, timestamps, references, trust levels), never the text of a log; an untrusted log keeps trust 0.6 whatever it claims.

## 4. Frontend (`RcaPanel.tsx`, in the incident details; existing design kept)
Final decision (conclusive / weak / INCONCLUSIVE, with reasons), roles table (cause vs symptom, basis, temporal hint), service dependencies with roles, timeline of first anomalies (offsets, coarse/exact, timestamp problems), hypotheses with evidence quality (score bar, independent sources, trust, freshness, supporting ids, contradicting findings, missing evidence), first vs updated diagnosis with the revision steps and the history across rounds, and recovery feedback with its caveats. No record = no content ("No causal analysis is recorded"), nothing is generated.

## 5. Changed files
New: `backend/app/rca/{__init__,temporal,causal,quality,feedback,report}.py`, `backend/app/agents/state_reconcile.py`, `backend/app/api/rca.py`, `backend/tests/{test_rca_reasoning,test_state_reconcile}.py`, `frontend/src/RcaPanel.tsx`.
Modified (core, declared in `docs/zero_code_declared_changes.json`): `agents/{diagnosis_agent,hypothesis_validator,orchestrator,planning_agent,multi_fault_nodes}.py`, `api/routes.py`, `chaos/lab.py`, `database/{incidents.py,schema.sql}` (column `rca_state`, migrated for old databases), `schemas/{analysis,incident,system}.py`, `tools/traces.py` (trace start time), `asyncwork/evidence.py` (condition onset), `frontend/src/{api.ts,Incidents.tsx}`, `scripts/fileproc_real_test.py` (see 7).

## 6. Automatic tests
| Test (mock / synthetic) | Result |
|---|---|
| 1 single root cause · 2 cascade · 3 two independent causes · 4 coinciding unrelated events · unknown without evidence | PASS |
| 5 misleading first hypothesis · 6 diagnosis corrected by new evidence (first and final kept, reason recorded, rounds bounded) | PASS |
| 7 contradicting evidence · 8 missing evidence · quality gate by configured threshold · duplicates / five records of one log = one source · model confidence not an input · memory/feedback are priors | PASS |
| 9 fabricated evidence id rejected | PASS |
| 10 invalid / future / stale / missing timestamps; clock tolerance; coarse monitor fallback | PASS |
| 11 worker stalled vs queue unreachable (roles, onset on the timeline) | PASS |
| 12 failed recovery → re-analysis (small capped penalty, alternatives stay, caveats); successful recovery (≤ +0.05, not independent evidence); unapplied action | PASS |
| 13 incident memory compared (prior, not counted) | PASS |
| 14 prompt injection in a log (role and trust unchanged) | PASS |
| 15 multi-fault: separate evidence/quality per cause; existing multi-fault suite unchanged | PASS |
| 16 recovery state consistency: legacy contradiction repaired on read, no upgrade without a passing end-to-end check, newest check wins, orchestrator re-analysis keeps FULLY_RECOVERED (the test fails without the fix) | PASS |
| no repeated question for unchanged evidence; history across rounds; old database migrates; `/rca` endpoint; orchestrator stores the record; later healthy analysis does not erase the diagnosis | PASS |
| 17 `tsc -b`, `npm run build` | PASS |
| Whole backend suite, fileproc (14) and notification (18) demo tests, `compileall`, `docker compose config`, zero-code check (0 undeclared) | see section 9 |

## 7. Real Docker smoke tests (isolated file-processing stack, mock LLM, single runs, not benchmarks)
`scripts/fileproc_real_test.py` gained `--approve` (the scripted operator approves only file-processing incidents in the isolated test stack and logs each approval), waiting for a stopped experiment, a decision timeline, a re-read of the incident 20 s later, and the RCA printout.
| Run | Result |
|---|---|
| Phase 0, `fileproc_worker_stalled` × 2 after the fix | PASS: `FULLY_RECOVERED` / `passed` at once and 20 s later (before the fix: `PARTIALLY_RECOVERED` / `not_started`) |
| RCA, `fileproc_worker_crash` | PASS: conclusive, `worker` root cause (quality 0.95, 4 independent sources), `api` cascading failure, recovered |
| RCA, `fileproc_worker_stalled` | PASS: conclusive, `worker` root cause, `api` cascading failure, feedback "fixed" kept in the history; an earlier run showed the detailed record being erased by the healthy re-check (fixed by `merge_rca`, then confirmed) |
| Failed-recovery re-analysis, wrong-first-hypothesis correction, quality-gate INCONCLUSIVE | NOT TESTED live (covered by the mock tests; a real failed recovery cannot be produced safely without a purpose-built fault) |
| Real Gemini | NOT TESTED (not requested) |
| Benchmarks / repeated experiments | NOT TESTED (out of scope) |

## 8. Remaining limitations
- Quality thresholds and the weights are heuristics set by hand (documented, configurable per system); they are not calibrated against labelled incidents and are not probabilities.
- Onset times of logs come from the service's own clock; a service with a wrong clock is only detected when its time is invalid or in the future.
- A cause nothing measures (a service without logs, health endpoint or metrics) cannot be classified better than `unknown`/`symptom`.
- `correlated_event` needs two separate roots with no graph path; correlation inside one cascade is not modelled.
- The reasoning record belongs to the newest diagnosis, plus a history of the earlier ones; very old incidents have none (`available: false`).
- The `reconcile` rule only repairs incidents with tracked faults (multi-fault path); single-fault incidents set both fields themselves.
- INC noise: while other registered systems have their containers down the backend opens (correct) incidents for them; the mock model cannot diagnose them without evidence.

## 9. Final verification
| Check | Result |
|---|---|
| Whole backend suite (after the last change) | PASS: 617 tests collected, 617 progress dots, 0 F/E, `-rfE` lists nothing (pytest again prints no summary line in this environment; the count was checked with `--collect-only`). New in this feature: 48 tests (`test_rca_reasoning` 41, `test_state_reconcile` 7). One earlier full run failed only `test_zero_code_transfer` (a stale declaration for a file outside the core set): fixed, 15/15 pass. |
| fileproc demo tests 14, notification demo tests 18 | PASS |
| `compileall`, `docker compose config` | PASS |
| `tsc -b`, `npm run build` | PASS |
| `scripts/zero_code_check.py verify` | PASS: 24 declared changes, 0 undeclared, 0 stale, 0 hard-coded identifiers |

## 10. Blockers for the next stage
None blocking. Open items: live failed-recovery / quality-gate runs (mock-tested only), calibration of the quality weights, and a real-Gemini comparison of the same scenarios (not done on purpose, to save quota).
