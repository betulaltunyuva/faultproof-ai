# Advanced features

Back to the [README](../README.md). Each feature is switched by configuration (`systems/*.yaml` or an environment
variable) and covered by unit tests with fakes; the table *What was verified how* says what was also run on Docker or with
the real model. Longer per-feature reports are in this folder (`*_REPORT.md`).

Seven features were added on top of the seven agents. Each one is switched by configuration (`systems/*.yaml` or an
environment variable), is covered by unit tests with fakes, and, where it touches Docker, by a separate, explicitly named
integration command. The *Verified* column of the table at the end says exactly what was checked how.

## 1. Chaos Lab (dashboard tab *Chaos Lab*)

Start a real fault from the dashboard and watch Monitoring → Diagnosis → Planning → Safety → Recovery → Verification
react. Every experiment has a unique id (`EXP-…`), timestamps, an event history, a result report and a JSON/CSV export, all
in SQLite. Outcomes are shown separately: *recovered and verified*, *recovery failed*, *blocked by Safety*, *not detected*,
*agents timed out*, *stopped by operator*.

* Scenarios: service crash (Redis), HTTP errors, high latency, a controlled **network** fault (Toxiproxy latency / timeout
  between order and inventory) and a **double fault** (Redis down + order errors). Phase 5 fault scenarios are reused as they
  are; new ones live in `experiments/lab_scenarios/`.
* Safety: nothing outside the scenario allow-list can run; containers and service URLs are checked against the system
  definition; one experiment at a time; the system must be healthy and have no open incident to start. Starting/stopping needs
  `FAULTPROOF_CHAOS_LAB=1` **and** a request from the local machine (or `X-Lab-Token` = `FAULTPROOF_LAB_TOKEN`; a configured
  token is always required); requests with a foreign `Origin` are refused. Cleanup runs in `finally`, also after a crash
  (experiments left `running` are cleaned and closed at the next start).
* Network scenarios need the isolated overlay: `docker compose -f compose.yaml -f compose.chaos.yaml up -d` and
  `FAULTPROOF_TOXIPROXY_URL=http://127.0.0.1:8474`. A restart cannot remove a network toxic, so such a fault is expected to
  end in *recovery failed*: that is the honest result, and the lab removes the toxic itself in cleanup.

## 2. Evidence-based hypothesis testing (Diagnosis)

With `analysis.hypothesis_testing: true` the Diagnosis Agent no longer trusts the model's ranking alone
(`backend/app/agents/hypothesis_validator.py`). It weighs the model's candidates **and** structural rivals (dependency
origins, what the leaders depend on), records supporting / contradicting evidence and missing evidence for each, runs a bounded number
of **read-only tests** (`health_probe`, `error_logs_probe`: plain GETs of URLs from the system definition), re-scores and
re-ranks. A first guess that is demoted is shown as such. If the evidence does not separate the hypotheses the result is
**inconclusive** and the Safety Agent refuses an automatic action (`diagnosis_conclusive`). Scores are explicit heuristic
weights, **not probabilities** (the UI says so). The evidence-id check is unchanged: every cited id must have been
collected (or produced by a test) in that run.

**Are the hand-set weights right? Checked against known root causes** ([RCA_CALIBRATION_REPORT.md](RCA_CALIBRATION_REPORT.md),
`scripts/rca_calibration.py`, 2026-12-13). All 25 commerce and file-processing Chaos Lab scenarios ran once on real Docker with the
real executor and the mock LLM; the validator's inputs were recorded (`FAULTPROOF_EVIDENCE_DUMP`, off by default) and the ranking is
replayed offline with any weights (the replay reproduces the live ranking in 25/25 incidents). Results:
* hand-set weights: the leading hypothesis is a true cause in **24/25** incidents (MRR 0.97). The miss is `network_latency_inventory`,
  the known limit: the delay sits on the network in front of inventory, inventory itself measures healthy, and no repair action
  removes it (the incident ends honestly as "recovery failed").
* **learned weights** (a ranking model linear in the same features, leave-one-scenario-out cross-validation): **19/25 (76 %)**
  on held-out scenarios. Fitting the weights to this little data does worse than the hand-set ones, so they stay.
* sensitivity (500 draws, every weight at random within +-50 %): 22 of the 24 correct incidents stay correct in every draw;
  `fileproc_worker_stalled` (margin 0.23) turns wrong in 2 % of the draws.
  The weak spot is `fileproc_api_latency`: api (0.70 from its own errors, latency and position) leads queue by only 0.008, and
  queue's 0.59 is **all indirect** (it has no health endpoint and no logs): the api logs that name it (+0.24), its place in the
  graph (+0.25) and a memory prior from the preceding `fileproc_queue_down` incident of the same run (+0.10), plus the model's 0.8.
  In about half of the draws queue wins. Not changed on the strength of one incident; it is the reason the validator marks
  "no health endpoint / no logs" as missing evidence, and the case a real deployment should label first.
* 16 of the 25 weights changed no answer on this data, set to 0 or doubled (deploy, OOM, resource, traces, feedback...): the scenarios
  hold no evidence they act on, which is not evidence that they are useless (they are covered by unit tests of their own).

## 3. Risk-aware recovery and human approval

`backend/app/agents/risk.py` classifies every proposed action as `low / medium / high / unacceptable` from facts only:
action type, the service's `criticality` and kind, its blast radius (how many services depend on it), an inconclusive or rule-based
diagnosis, earlier failed attempts, policy violations. **The model's own opinion of risk is never read.** `safety.risk.auto_approve_up_to`
(YAML, default `high` = the behaviour before this feature) decides which levels run automatically; riskier ones wait for a
human in the dashboard (*Recovery approvals*) for `approval_timeout_s`, after which the request expires and nothing runs.
`unacceptable` is rejected. Exactly-once: an approval can be used once (`consume`), and an action can be claimed once per
incident round (`recovery_ledger`). The orchestrator's final decision carries a *risk before / risk after* report.
Decisions are recorded (who, when, note). Approving needs the local machine or `FAULTPROOF_APPROVER_TOKEN`.
All actions still go through the recovery executor; the dashboard has no Docker access.

**The executor checks for itself that the chain was passed.** It carries out an action only with a grant that the backend's
action gate signs after Safety (and, when needed, a human) approved it: HMAC-SHA256, bound to the incident, the action id, the
action and the target, valid for 60 s (`backend/app/security/grant.py`, `recovery-executor/executor/grant.py`). A direct
`POST /actions` without one is refused (HTTP 403) and audited. The action id is reserved atomically in the executor's audit
database before anything happens (a primary key and one write transaction), so the same action, and so the same grant, runs at
most once, also when two requests or two executor processes arrive at the same moment. Tests: `backend/tests/test_executor_grants.py`
(forged, re-targeted, expired, other-key and replayed grants; 8 simultaneous requests and two executor processes on one audit log:
one restart). The rule-based baseline of the experiments has no Safety step by design and signs its own grants; it is never part of
the running platform.

*Design decision:* the wait for a human is a node of the existing LangGraph graph that polls the database, not a LangGraph
`interrupt`: the graph runs in-process without a durable checkpointer, so an `interrupt` could not survive a restart any
better, and requests left pending by a restart are cancelled explicitly at startup.

## 4. Distributed tracing

The commerce services export OpenTelemetry spans (OTLP/HTTP) to **Jaeger** (`fp-jaeger`, UI on `127.0.0.1:16686`); the
`traceparent` header carries one checkout through gateway → order → inventory → Redis. Logs carry the `trace_id`. The Diagnosis
Agent reads recent traces (read-only, optional: if Jaeger is down or empty it says so and continues on logs and metrics) and cites them
as evidence (`trace:<id>`). The dashboard shows a waterfall per trace (also per incident, with the traces that crossed an
affected service), error spans in red, and a link to Jaeger. **A trace shows which call failed first and when, not why**: the
UI, the model instructions and the hypothesis scoring treat it as an observation of weak weight, never as proof of cause.

## 5. Incident memory (dashboard tab *Memory*)

Every analysis writes one record: a signature (affected services, error kinds, failing links: no raw logs), the first
diagnosis, the confirmed root cause (only after a verified recovery), what was tried and whether it worked, was rejected or
failed, and whether the first diagnosis was wrong. Retrieval is weighted Jaccard similarity in SQLite
(`backend/app/memory/`; `MemoryIndex` is the seam for a vector index later). Diagnosis gets similar incidents as evidence labelled
*PRIOR (not proof)*; Planning marks options that failed before in a similar incident and puts them behind alternatives. A past
success is **never** an approval: the action goes through Safety (and the risk gate) again. Secrets and personal data are
redacted before anything is stored. Incident details show similar incidents with what matches and what differs.

## 6. Benchmark and ablation study

`scripts/run_ablation.py` compares five systems on the same scenarios: rule-based baseline, graph-based RCA, multi-agent
without memory, with hypothesis verification, and the full system, with k/n, 95% intervals, mean and median times, LLM
calls/latency/estimated cost, unfinished-run rate and failed calls, in separate sections for mock and real LLM. The report states for each
step whether the data supports a difference. Phase 5 results are never touched. See [`experiments/README.md`](../experiments/README.md).
**Mock-LLM run, 2026-12-12 and 2026-12-14** ([report](../experiments/reports/ablation_ablation-mock.md)): 3 repetitions, 93 runs, all
completed (the first repetition on 2026-12-12, the second and third on 2026-12-14 with the code of `e45034d`; two runs of the first
repetition were started again because an alarm opened during warm-up, before any fault). The rule-based baseline detected all 12
faults but restarted the wrong service in 9 of 12 (root cause 3/12, 25 %), the system stayed broken in 9 of 12 and it **declared
success 9 times out of 12**. Graph-based RCA found the root cause 12/12, really recovered 12/12 with no false claim, in 14.6 s median
from fault to verified health. With three repetitions these three differences are **supported** (the 95 % intervals do not overlap).
The three multi-agent systems found the root cause 18/18, really recovered 12/12, never claimed a recovery that did not happen (0/18),
ended the failed-recovery scenario as *needs attention* instead of *recovered*, and Safety decided correctly on all 12 plans labelled
safe or unsafe; the agents' analysis made them slower (60-62 s median). No false alarm in the control runs.
With a mock LLM the report finds **no supported difference** between graph RCA and the multi-agent systems, or between the
multi-agent variants: a mock answers the same way in all of them, and these numbers say nothing about a real model.
The failed-recovery and safety scenarios are run only for the systems that have a Safety and a Verification step.
**Real-LLM run, 2026-12-16 to 2026-12-20** ([report](../experiments/reports/ablation_ablation-gemini.md)): Gemini `gemini-3.6-flash` on the
free tier, the three multi-agent variants only (the rule-based baseline and graph RCA use no LLM, so their numbers above stand),
2 repetitions, 42 completed runs, spread over five days by the free tier's daily quota (a third repetition did not fit before the
deadline). Every variant: root cause first in **12/12** incidents, really recovered in every run of the four ordinary fault
scenarios (**8/8**; the failed-recovery scenario's ineffective repair was caught and reported as *needs attention*),
**0/12** false recovery claims, no false alarm in the control runs, Safety correct on every labelled plan. So on these
scenarios the three variants do **not** differ: the model finds the root cause unaided, and hypothesis testing and memory have
nothing to correct (a ceiling). What they add is shown where the model's first guess is wrong (feature 2 and
[the root-cause weight check](RCA_CALIBRATION_REPORT.md)), not by these scenarios. Cost of the real model: about 50 s per call
in those days (the model was often overloaded), about 4 min from fault to verified health; 8 attempts ran out of time or
quota and were repeated (listed in the report); 3 of them, on the first day, failed only because a call was refused during an
overload pause, which led to the improved overload handling of feature 7. The dashboard's Experiments tab shows both studies.

## 7. AI failure resilience

`backend/app/llm/gemini.py` tells 429 (per minute), the **daily quota**, 503/5xx, timeouts, connection errors and a refused
key apart, retries the transient ones with backoff (the server's hint wins, capped), keeps below `LLM_MAX_RPM` and, once the daily quota is
gone, sends **no further request** until it is due to reset. An overload (503) gets one retry after a longer wait; if the model is still overloaded or the call times out, no request is sent for a cooldown that doubles while the overload lasts (60 s up to 10 min). This came from a live finding: during a Gemini "high demand" outage on 2026-12-14/15, five retries per call used up the free tier's whole daily quota in about ten minutes (the refused attempts evidently count too). Every message is scrubbed of the API key. `MeteredProvider` counts requests,
latency, failures by kind and estimated tokens/cost (`LLM_PRICE_IN_PER_1M` / `LLM_PRICE_OUT_PER_1M`; without prices no cost is claimed), reuses the
validated answer to an identical question for a few minutes, and drives the header badge: **AI Available / Degraded Mode /
Quota Exhausted / Unavailable**, and **Mock LLM** (never shown as a live model). If the model is unreachable and
`analysis.deterministic_fallback` is on, Diagnosis falls back to a rule-based, read-only ranking from the dependency graph and
the evidence, labelled as such and counted as riskier; **Planning has no fallback**: no model, no plan, no automatic action.
A recovery is still only "successful" after Verification passed.

## 8. Multi-fault intelligence

An incident can hold **several independent root causes** ("faults"). `analysis.multi_fault: true` in `systems/*.yaml` switches it on
(both demo systems have it); with it off, or with a single cause, the old single-fault pipeline runs unchanged.

* **Separating causes** (`backend/app/agents/fault_analysis.py`, no LLM, no service names): a service is a *root cause* if nothing
  failing sits below it in the dependency graph, **or** if it shows a cause of its own although something below it also fails
  (an error it logged that is not a reaction to a dependency, or a health endpoint that does not answer at all). Everything else is a
  *victim* attached to the roots beneath it: a cascade is ONE fault, a shared victim belongs to both of its causes, unrelated
  symptoms are never forced onto one root, old log lines from earlier experiments are ignored, and a cause the model did not name is
  added (marked as found by evidence). Every failing service gets a read-only health test, so a crashed service that has no logs is still found.
  It is a heuristic over evidence: a second fault that leaves no own-origin signal can be missed.
* **Per-fault state** (`FaultState`, stored in the incident): id, root cause, victims, supporting/contradicting evidence, planned action and
  rationale, expected impact, risk, safety decision, recovery and verification status, attempts, notes. When Monitoring first saw each
  service failing is kept (`service_first_seen`). One open incident per system stays the rule: new failing services join it
  (duplicate alarms for known services add nothing) and trigger a new, bounded analysis (`analysis.max_reanalysis`).
* **Planning** (`recovery_plan.py`): one planning answer per fault, merged into ordered steps: what others depend on is repaired first, the
  same action on the same target becomes one step, a step records which other faults it touches, and a fault the model will not act on
  gets no step ("needs attention"). Steps run strictly one after the other.
* **Safety, approval, recovery**: every step is reviewed on its own (its own risk level and, if risky, its own human approval), goes through the
  one-shot ledger and a per-target busy check, and is executed only by the recovery executor. A step whose prerequisite was not carried out is
  not run. Attempts are bounded (`max_recovery_attempts` + 1 per extra fault); a fault that did not recover after its attempts goes to a person.
* **Verification**: each fault is verified on its own services (health + error rate/latency from Prometheus; services shared with another
  unrepaired fault are left to the end-to-end check), then the real transaction is checked. Overall states: **FULLY_RECOVERED** only if every fault
  was verified AND the real transaction works; **PARTIALLY_RECOVERED** (Redis back, order still failing is *not* success); **FAILED**;
  **NEEDS_ATTENTION** (no safe automatic action); **INCONCLUSIVE** (nothing to verify against). The Chaos Lab keeps this apart from its own cleanup:
  faults still active when cleanup began are listed as repaired by the lab, never as an agent recovery.
* New lab scenarios (isolated demo system only): `multi_inventory_latency_order_errors`, `multi_two_service_crashes`, `multi_cascade_single_root`,
  `multi_partial_redis_and_network`, `multi_success_and_failed_action`, `multi_duplicate_alarm_order`, `multi_staggered_redis_then_order`, besides
  `double_fault_redis_and_order`.
* Storage: three nullable columns (`faults`, `recovery_state`, `service_first_seen`) are added to `incidents` by `ALTER TABLE` for older databases; the old
  `proposed_action` / `recovery_status` / `verification_status` fields stay and mirror the multi-fault run (first step, any executed, fully verified).

## What was verified how (features 1-8)

| Feature | Unit tests (fakes, no Docker/LLM) | Real Docker run (mock LLM, no quota) | Real Gemini |
|---|---|---|---|
| Chaos Lab | ✅ outcomes, cleanup, conflicts, auth/origin | ✅ Redis down, inventory errors/latency, double fault, Toxiproxy network latency, via the dashboard API | not run |
| Hypothesis testing | ✅ re-ranking, tests, inconclusive | ✅ ≥2 hypotheses and read-only tests on every real incident | not run |
| Risk and approval | ✅ levels, approve/reject/expire, exactly-once | ✅ acceptance suite ([ACCEPTANCE_REPORT.md](ACCEPTANCE_REPORT.md), 41/41 on 2026-12-13): a request that expires (nothing executed), one step approved and verified while the next is rejected and not executed, and the HIGH-risk queue restart of the file-processing system approved by a scripted operator, then executed and verified | not run |
| Tracing | ✅ Jaeger JSON, evidence, API | ✅ real traces gateway → order → inventory → Redis, used as evidence | n/a |
| Incident memory | ✅ | ✅ a second incident found the first as *PRIOR* evidence | not run |
| Ablation | ✅ plan, graph RCA, reports | ✅ 31 runs, 1 repetition, 2026-12-12 (§6): the baseline claimed 4 recoveries that did not happen; graph RCA and the agents 0; no supported difference between graph RCA and the agents with a mock | not run |
| AI resilience | ✅ every error kind, quota, status, fallback | mock status only | ✅ seen live on 2026-12-14 and 2026-12-15: real timeouts and HTTP 503 from Gemini were retried with back-off, the status went to *degraded*, and once the daily quota was used up no further request was sent ("daily quota exhausted earlier; no request sent"); no run claimed a recovery while the model was unavailable |
| Multi-fault intelligence | ✅ separation, plan, per-step safety/approval, partial/full states, migration, re-analysis, concurrency | ✅ two faults separated and both repaired (Redis + order errors, two crashes, a second fault appearing 40 s later: `FULLY_RECOVERED`, `agents_recovered=true`) | not run |

Honest limits seen in the real runs: a network fault on the order → inventory link was detected but attributed to `order`
(the ranking is a heuristic, not an oracle) and a restart cannot repair it (*recovery failed*, then the lab removed the toxic);
in the double fault the first Redis restart was verified but the order fault remained, and the next round was stopped by Safety
(inconclusive diagnosis). The reports say so instead of rounding it up.

## 9. Counterfactual Recovery Simulator

Before the real system is touched, the Orchestrator tries the candidate recovery plans in isolated, throw-away copies of the demo system (`compose.sim.yaml`, one `fpsim-*` compose
project per plan: own network, generated container names, no volumes, loopback ports, resource limits). The observed fault is re-created from what can be *read* from the real system
(stopped container, fault-configuration endpoint), each plan is applied, judged by the Verification Agent with real test transactions, measured (error rate, p95, recovery time, side effects)
and removed again. Plans are ranked with reasons; only a plan that recovered the sandbox completely goes on to the normal Safety review, risk assessment and human approval, which still run
for real. If nothing could be simulated, the report says so and the unchanged pipeline continues (`simulation.on_unsupported`). Configure per system in `systems/*.yaml` (`simulation:`);
details and test results: `docs/COUNTERFACTUAL_RECOVERY_REPORT.md`; real-Docker check: `backend\.venv\Scripts\python.exe scripts\simulation_docker_test.py`.

**Degradations, not only failures.** A fault the learned anomaly detection finds below the thresholds leaves the transaction working, so the simulator used to
stop at "the real system answers correctly: nothing to reproduce" and the repair went ahead without simulation evidence. Now, when the transaction works but a
fault state can still be read from the real system, the sandbox first measures its own healthy baseline, then re-creates the fault and must be measurably
worse than that baseline (by more than the system's own `monitoring.anomaly.min_latency_change_s` / `min_error_ratio_change`); a plan counts as recovered
only if it brings the sandbox back within that margin of its baseline (a failed check is measured once more, so one noisy sample cannot fail a repair). If
the sandbox does not get measurably worse, the plan stays INCONCLUSIVE and the pipeline continues as before. Live, +250 ms on inventory, 2 runs: sandbox
p95 0.043–0.057 s normal -> 0.284–0.302 s with the fault -> 0.028–0.051 s after the plan. Both plans (`rollback_config`, restart) recovered the sandbox
each time; the lower-risk rollback was chosen, executed on the real system and verified there; the simulation took 18–19 s. The dashboard shows the three
measurements side by side.

**All three systems.** The notification system got its own throw-away copy (`compose.sim.notification.yaml`, a `simulation:` block in its file; no code).
Live (`scripts/notification_completion_test.py`, mock LLM): worker stopped -> restart simulated RECOVERED in 25.6 s; queue stopped -> restart RECOVERED in
18.5 s; worker failing every job -> `rollback_config` RECOVERED in 12.6 s and restart in 15.1 s, the lower-risk rollback chosen. Each time the chosen plan
was then executed on the real system and verified, and the copy was removed (3 scenarios, 57 of 57 checks).


## 10. Adversarial Agent Security Lab

Logs, traces, remembered incidents and model output are treated as untrusted data: free text is neutralised structurally (known-shape fields only, instruction-like text withheld), evidence carries
its trust level and incident, the model's citations are checked against what was really collected, contradicting evidence makes a diagnosis INCONCLUSIVE, and a deterministic `ActionGate`
(allow-listed tools with Pydantic parameters, a Safety ticket, a matching human approval, one use only) stands between every agent and the recovery executor. The **Security Lab** tab runs 13
synthetic attack scenarios (TEST MODE, in-memory, no Docker/network/real LLM) and records every decision; download the report there or via `/api/security/report`.
Details and results: `docs/ADVERSARIAL_SECURITY_REPORT.md`.


## 11. Intelligent recovery strategy selection

The Planning Agent's options become *strategies* (`backend/app/agents/strategy.py`): each is checked against hard policies first (allow-lists, protected services, root-cause candidates, unacceptable risk,
busy targets, overlapping steps, an action that already failed on an unchanged diagnosis, a failed simulation), the survivors get a transparent, configurable comparison score
(`systems/*.yaml: strategy:`; not a probability of success), simulation measurements and incident memory feed into it (capped), and the best one goes on to the unchanged Safety Agent / human approval /
ActionGate. After a failed verification the next round picks a different safe alternative or stops with NEEDS_ATTENTION. The incident page shows the comparison ("Recovery strategy comparison");
`GET /api/incidents/{id}/strategies`. Details: `docs/INTELLIGENT_RECOVERY_STRATEGY_REPORT.md`.

## 12. Async failure intelligence and advanced root-cause reasoning

Systems with an `async:` section (`systems/*.yaml`) are observed through queue depth, oldest pending job, worker heartbeat, last success, throughput and failure/retry counts; a running container is not "healthy" if no job completes. Recovery is verified with real synthetic jobs. Details: `docs/ASYNC_FAILURE_INTELLIGENCE_REPORT.md`.

Diagnosis separates **root cause, independent failure, cascading failure, symptom, correlated event and unknown** (`backend/app/rca/`): the dependency graph and the evidence decide, the order in time only supports or contradicts. Evidence is scored per independent source (five records of one log are one source), the model's confidence is never treated as a probability, and thin evidence ends as INCONCLUSIVE. The first diagnosis, the corrected one and the reason are kept per round; recovery outcomes feed the next diagnosis as feedback (a failed action questions a hypothesis, a success does not prove it). The overall recovery state of an incident is reconciled in one place (`state_reconcile.py`). The incident page shows it all ("Root cause analysis"); `GET /api/incidents/{id}/rca`. Details: `docs/ADVANCED_ROOT_CAUSE_REASONING_REPORT.md`.

## 13. Predictive failure detection (early warnings)

Systems with a `predictive:` section (`systems/*.yaml`) are watched through the **history** of their metrics (Prometheus range queries, timestamps kept): error rate, p95 latency, throughput, SLO error-budget burn, memory/CPU when exported, and for queue + worker systems queue depth, backlog growth, heartbeat age, job duration, retries and completion rate. Only metrics a system really exports are used; missing, stale, gappy or too short series are reported as *insufficient data*, never as normal or abnormal. The methods are light and explainable (robust baseline, EWMA, Theil-Sen slope, rank correlation, threshold proximity, a linear forecast with stated limits); nothing is trained.

**A warning is not an incident.** It has its own statuses (`PREDICTIVE_WARNING`, `CONFIRMED_ANOMALY`, `ACTUAL_INCIDENT`, `RESOLVED_WARNING`, `EXPIRED`, `UNKNOWN`) and table; it needs a confirmation window, is deduplicated, cooled down and closed with hysteresis; and it never starts a recovery. Only read-only things happen (an extra health re-check, a bounded faster evaluation, suggestions for a person). If a real incident follows, the warning is linked to it and the normal Diagnosis → Planning → Safety → Approval → Recovery → Verification chain applies. Dashboard tab *Predictive*; `GET /api/systems/{id}/predictive`. Details: `docs/PREDICTIVE_FAILURE_DETECTION_REPORT.md`.

**Validated against real faults** ([PREDICTIVE_VALIDATION_REPORT.md](PREDICTIVE_VALIDATION_REPORT.md), `scripts/predictive_validation.py`,
2026-12-13; real Docker, Prometheus and executor, the system definitions unchanged). Gradual faults, three runs each; lead time = the
incident was opened (by any detector) minus the first warning on the metric the fault moves:
* memory leak of order (until OOM): warned before the incident **3/3**, 32-40 s ahead. The request metrics stay normal while memory
  fills, so this is the case where the early warning is the only early signal.
* error-rate ramp of order: **3/3**, 10-19 s ahead (error-budget burn).
* latency ramp of inventory: **3/3**, 6-13 s ahead.
* slowdown ramp of the file-processing worker: **0/3**. The learned anomaly detection opens the incident at about 400 ms per job
  (normal: 25 ms) before the queue grows, so the trend warning has no room. Not a miss of a failure: the failure is caught earlier by
  another layer.
The incidents of the latency and error ramps opened far below the static thresholds (at 150 ms of 1000 ms, at 8 % of 20 %) because the
learned anomaly detection and the SLO check react early; the lead times are measured against those, not against the thresholds.
False alarms: transient 15 s spikes gave a warning in 4 of 6 runs (a spike stays in the 30 s rate / p95 window after it ended; the 12 % error spikes also opened incidents through the 5 % SLO check, which is that check doing its job). Healthy
traffic with a load step gave 3 warnings in 20 min, all "throughput drop" when the load peak ended. **Fixed**: a falling request rate
while the service's own errors and latency are measured and normal is a change in demand and raises no warning on its own
(`_demand_change_only` in `backend/app/predictive/assess.py`); the same 20 min run after the fix: 0 throughput warnings, 1 CPU-growth
warning while the load doubled, 0 incidents.

## 14. Realistic faults: bad deploy, connection-pool exhaustion, memory leak

Three failures that a restart or a config reset handles very differently. Chaos Lab scenarios: `bad_deploy_order`, `pool_exhaustion_inventory`, `memory_leak_order`, `bad_deploy_with_redis_down` (double fault: one rollback + one restart), all in `experiments/lab_scenarios/`.

* **Bad deploy + `rollback_deployment`.** Every demo service has `GET /release`, `POST /release {"version"}`, `POST /release/rollback`. **How a deploy is modelled:** both versions (good `1.4.0`, bad `1.5.0` = a real code bug: order sends a wrong field to inventory, inventory answers 422, order answers 500, `/health` stays 200) are inside the same image; a deploy is a *switch of the active version*, stored in a file inside the container (`/app/state/release.json`). That is deliberate: a `docker restart` keeps the file, so **a restart does not fix a bad deploy**, as in real life. The executor has **no** power to pull an image, replace a container or run compose; its only deploy action is `POST {release_url}/rollback`, after which it reads `GET /release` and reports `failed` unless the previous version is really active. Safety rejects a rollback when there is no previous version or the previous version was also unhealthy (no verified healthy period, measured from Prometheus; unreadable data fails closed); an outage of *another* component while the old version was active does not count against it: the old version is a safe target if it passed Monitoring's own health test - one monitoring window with enough requests and a 5xx share below the threshold - while it was active (found by the acceptance suite: a Redis outage just before the bad deploy had made Safety refuse the rollback). Diagnosis gets read-only "recent change" evidence ("1.5.0 became active 40 s before the first error"); a deploy that happened *after* the first error weakens that hypothesis. The simulator copies the release state into its sandbox, or honestly reports the plan as *not simulated*.
* **Connection-pool exhaustion (inventory → Redis).** The pool is fixed (`REDIS_POOL_MAX`), a leak path keeps connections, waiting requests end in 503, Redis stays healthy. Diagnosis blames inventory, not Redis, from `db_pool_in_use` / `db_pool_max` (generic `analysis.resources` in the YAML), the "pool exhausted" log and a healthy Redis. Right fix: restart inventory. `rollback_config` only switches the trigger off; leaked connections stay, verification fails and the retry mechanism chooses a restart.
* **Memory leak (order).** The container has a memory limit (256m, `compose.yaml` and `compose.sim.yaml`); latency grows, then the kernel kills it (OOMKilled, exit 137). The executor's read-only `GET /containers/{name}` reports `oom_killed` and `exit_code` and Diagnosis uses it. Predictive detection (feature 13) warns early through the generic `memory_usage_ratio` signal (warning only, never a recovery). A restart is the right immediate action, but the report says honestly that the root cause is a code leak that **will come back**; incident memory marks a repeated signature as a "recurring incident".
* **Verified on real Docker** (mock LLM, recovery executor, Chaos Lab; `scripts/chaos_lab_integration_test.py`, 4 runs per scenario, 8 Dec 2026):

  | Scenario | Result | Action chosen by the agents | Detection (MTTD) | Total |
  |---|---|---|---|---|
  | `bad_deploy_order` | 4/4 recovered | `rollback_deployment` order 1.5.0 → 1.4.0 | 20.6–29.1 s | 133–151 s |
  | `pool_exhaustion_inventory` | 4/4 recovered (Redis never blamed) | `restart` inventory | 18.2–22.3 s | 109–118 s |
  | `memory_leak_order` | 4/4 recovered | `restart` order | 82.9–95.7 s (time for the leak to hurt users) | 157–172 s |
  | `bad_deploy_with_redis_down` | 4/4 fully recovered | `restart` redis + `rollback_deployment` order | 15.3–21.8 s | 144–163 s |

  In a measured memory-leak run the predictive warning (`memory_usage_ratio`, order at 93% of its limit) was raised **56 s before** the incident. The 7 earlier lab scenarios were re-run after this change and all ended as expected.
* Limits: the simulator cannot reproduce memory growth (such plans end *not simulated*); a "deploy" is only a version switch, not a real image rollout.


## 15. Learned anomaly detection next to the thresholds (scikit-learn)

Systems can turn on `monitoring.anomaly` in their YAML. For every service, the Monitoring Agent then learns what *normal* looks like from the system's own healthy Prometheus history: the 5xx share, the p95 latency and the request rate over the monitoring window. Periods with an incident and samples that breach a threshold are left out. The models are re-fitted every 10 minutes. Nothing in the code knows what the system does. Two learned parts:

* a **learned normal range** per health signal: an upper fence Q3 + 3·IQR of the healthy history, plus a minimum change (2 points of 5xx share, 50 ms of p95). Quartiles are used, not a high percentile, because a fault that went unnoticed is still in the history. This was found on the live system: a few minutes of earlier sub-threshold faults made a 99th-percentile limit call +250 ms "normal".
* an **Isolation Forest** over the three signals together, for unusual *combinations*.

**Normal depends on the load.** The usual level and the range come from the training samples whose request rate is within 1.5x of the current one. Below every learned load, the lowest learned load is the reference (a fault that slows a service also lowers its throughput, because the clients wait). Above every learned load the detector gives *no verdict* for that service and says so at `GET /api/systems/{id}/anomaly` (`no_verdict`); the thresholds still apply. Only *higher* errors or latency count: a load change alone is never a fault.

**A finding must outlast the metric window.** A service counts only when it has been anomalous for longer than the monitoring window (commerce: 7 checks in a row, 35 s at a 5 s cadence; `min_duration_s` to change it). A short burst of slow requests keeps the window's p95 high for exactly one window; a fault stays.

Both rules came from a **long healthy recording** (`scripts/anomaly_soak.py`): healthy traffic whose load cycles between 1 and 15 req/s, replayed walk-forward exactly as the live monitor runs (re-fitted every 10 minutes from the last hour, starting with no history). On the first 40 minutes the first version raised **8 false alarms** (thresholds: 0): at 15 req/s the gateway's normal p95 is 80–180 ms instead of 24 ms, and twice a 25-second burst of slow requests (p95 190 ms) crossed the range. With the two rules: 0. The rules were developed on that recording only and then frozen; a separate 2-hour recording, which they had never seen, is the test (results in [ANOMALY_SOAK_REPORT.md](ANOMALY_SOAK_REPORT.md)).

**It decides.** With `detect: true` a lasting anomaly is a Monitoring finding like a threshold breach. Then:

* **Diagnosis** gets the detector's current verdicts as evidence (`metric:<service>:learned_anomaly`: value, usual level and limit at this load), and an anomalous service counts as currently failing.
* **Verification** asks the detector too. For a fault below the thresholds every older check passes *while the fault is still on*: the services are up, the transaction succeeds, no threshold is breached. A verification of those checks alone would confirm any repair, even one that changed nothing. So when the incident came from the learned detector, Verification confirms the repair only when the detector judges every service normal again in consecutive checks (`anomaly_check.state: normal`); still anomalous at the deadline is *partially recovered*, no verdict or no Prometheus is *inconclusive*.

With `detect: false` (shadow mode) every cycle is scored and shown, but no incident is opened from it. All three demo systems run with `detect: true`, each switched on only after a long healthy recording of its own raised no false alarm: commerce 2.7 h ([ANOMALY_SOAK_REPORT.md](ANOMALY_SOAK_REPORT.md)), notification 2.5 h ([ANOMALY_SOAK_REPORT_NOTIFICATION.md](ANOMALY_SOAK_REPORT_NOTIFICATION.md)) and file processing 2.5 h ([ANOMALY_SOAK_REPORT_FILE_PROCESSING.md](ANOMALY_SOAK_REPORT_FILE_PROCESSING.md)), each in two sessions on different days with the load cycling between 1 and 15 req/s. The same code, only an `anomaly:` block in each system file (`scripts/anomaly_soak.py record --system <file>`). Honest limits: on the two queue systems the latency hardly changes with the load, so even the first version raised no false alarm there (these recordings confirm the rules, they do not test them hard); the queue and the result service get no HTTP traffic of their own and are watched by their health checks and the async observer, not by a learned model.

**End to end on the real system** (`scripts/anomaly_e2e.py`, mock LLM; [ANOMALY_E2E_REPORT.md](ANOMALY_E2E_REPORT.md)): +250 ms on inventory (p95 about 490 ms, threshold 1 s). With the thresholds only, the fault stayed on for 3 minutes and **no incident was opened**. With the learned detector deciding, **3 of 3** injections were detected in 42–43 s, diagnosed as inventory, repaired with `rollback_config` and verified in 77–83 s after the injection, and the fault was really gone (the test never removed it itself). Building this test found a real gap: Diagnosis' evidence-conflict check called a service "healthy" whenever it was below the static thresholds, so the diagnosis became inconclusive and Safety refused the repair. A service with learned-anomaly evidence is no longer called healthy there.

The same fault is a Chaos Lab scenario (`subtle_latency_inventory`, one click in the dashboard). Demo rehearsal with
`scripts/chaos_lab_integration_test.py`, 10 runs in a row: **10 of 10** detected (40.6–47.2 s), diagnosed as inventory, repaired, verified, and the
system left clean.
The detector learns from about an hour of the system's own healthy traffic, so on a fresh clone it cannot find this fault yet. Until it has a
trained model for the services the scenario breaks, the Chaos Lab lists the scenario as unavailable and says why (samples so far, what is needed),
instead of letting it run and silently find nothing (`requires_learned_detection: true` in the scenario file).

**On the dashboard** (*Live system → Overview*, panel *Learned anomaly detection*): every service now against the normal it learned at this load
(for example inventory **469 ms / normal up to 55 ms** during the +250 ms fault, while the topology above still shows every service healthy by the
thresholds), whether the detector is deciding, in shadow mode or still learning, and how many of the required checks an anomaly has lasted.

**Measured** (`scripts/anomaly_benchmark.py`, a recording of the real Docker commerce system with injected faults, replayed through both detectors; full table in [ANOMALY_DETECTION_REPORT.md](ANOMALY_DETECTION_REPORT.md)):

| Detector | Faults found | Subtle faults (below the thresholds) | Mean detection time | False alarms in 18 min of healthy traffic (incl. a 3x load change) |
|---|---|---|---|---|
| Static thresholds | 2 / 5 | 0 / 3 | 24 s | 0 |
| Learned detector | 5 / 5 | 3 / 3 | 52 s | 0 |
| Both together (what Monitoring runs) | 5 / 5 | 3 / 3 | 42 s | 0 |

The learned detector found the subtle faults (+250 ms latency, 8 % errors, +150 ms with 5 % errors) in 49–57 s. The duration rule costs about 30 s of detection time; on the obvious faults the thresholds stay faster, and both run side by side.

**What the ablation shows (honestly).** The learned per-service baseline does most of the work: alone it finds the same 5 of 5, as does a One-Class SVM alone. **The Isolation Forest alone finds 1 of 5.** It cannot extrapolate: beyond the training data, 70 ms and 3 s get the same score, and the 5xx share was always 0 in training, so the forest has nothing to split on. Where normal depends on the load, the baseline itself is now load-aware; the forest remains for unusual combinations. Limits: one regular demo system with synthetic traffic.

## 16. Recovery time (MTTR) per stage, and where it was cut

Every incident has a timeline: `GET /api/incidents/{id}/timeline` splits the time into Monitoring (confirmation: first failing check → incident; the first failing check is now kept on the incident as `first_bad_at`), Diagnosis, Planning, Simulation, Safety, Approval, Recovery and Verification. It is built only from what the agents recorded, and it names the longest stage. The dashboard's agent pipeline shows the same times per step, the total, and the longest step highlighted.

`scripts/mttr_profile.py` measured it on the real Docker commerce system (mock LLM, 6 fault scenarios × 2 runs), before and after the changes; full tables in [MTTR_REPORT.md](MTTR_REPORT.md):

| | Before | After |
|---|---|---|
| MTTR, median of all 12 runs | 72.7 s | **63.5 s (−13 %)** |
| Detection (MTTD), median | 21.9 s | 14.4 s |
| Simulation, rounds with two candidate plans | 49–67 s | 29–52 s |
| Recovered / same action as before | 12/12 | 12/12 / 12 of 12 |

* **Simulation was the longest stage.** The candidate plans now run side by side, each in its own sandbox (`simulation.max_parallel`), so the stage takes about as long as the slowest plan, not the sum of all plans. Sandbox ports are reserved while a sandbox exists. The scenarios with two plans gained the most: −29 % (latency) and −17 % (bad deploy).
* **Monitoring checks every 5 s** (was 10 s, in the commerce YAML). The thresholds and the two confirming checks are unchanged.
* **Tried and rejected: shorter verification waits.** With a 1 s pause the SLO check ran while the services were still reconnecting. It reported a partial recovery, and the agents restarted healthy services. Verification (17.5 s) stays as it is, because it is what prevents a false "recovered".

**Where a simulated plan spends its time.** Every simulated plan now records seconds per phase (`phases`: start, healthy, reproduce, measure_before, apply, verify, measure_after, fault_checks, cleanup; `GET /api/incidents/{id}/simulations`). Measured on the real system (3 scenarios, `experiments/reports/mttr_phases.json`), a single plan took 15–27 s: starting the sandbox 2.8 s, waiting until it is healthy 3.1 s (container start-up), a restart 6.6–7.7 s, removing the sandbox 3.9 s, the sandbox verification 2 s. A plan that does NOT repair waits for the verification timeout (31 s), and with the plans side by side that plan sets the stage time. Two cheap changes, the verification waits untouched: the sandbox is removed without a graceful stop (`-t 0`, it is thrown away: 2.4 s instead of 3.5 s), and a starting or restarted sandbox service is probed every 0.25 s instead of 1 s. Re-measured (`mttr_phases_after.json`): every plan 1.0–2.9 s shorter, the simulation stage about 2 s shorter in each scenario (23.1 → 20.3 s, 29.3 → 27.3 s, 51.0 → 49.4 s). Single runs; the total MTTR of one of them rose because the real-system verification took 38 s instead of 18 s that time, a stage these changes do not touch. Not done: removing the sandbox in the background after the result is known (about 2.5 s more) would let sandboxes outlive their slot or complicate the always-cleaned-up guarantee.
