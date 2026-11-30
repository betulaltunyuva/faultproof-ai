# FaultProof AI: phase 5 experiment report

_Generated 2026-11-30 14:18 UTC. Raw data: `experiments/results/experiments.db` (local, not committed); per-run rows: `phase5_runs.csv`._

## How to read this

* Every run starts from a clean system, injects one fault at a recorded time, and compares what the system concluded with the scenario's ground truth (`experiments/scenarios/*.yaml`). Whether the system *really* recovered is checked independently of the system's own claim (five consecutive real checkout transactions, before cleanup, within the same 30 s grace period for every system after it declares it is done).
* **Multi-Agent** = the full pipeline (Monitoring, Diagnosis, Planning, Safety, Recovery, Verification). **Baseline** = the same threshold detection, but no LLM and no analysis: it takes the worst affected service (highest 5xx rate, then p95) as the root cause, restarts it and declares success without verification.
* Rates are shown as `k/n (percent) [95% Wilson interval]`. With only a few runs per scenario the intervals are wide: read differences smaller than the interval as "not shown".
* Runs where the LLM was unavailable (provider errors, not wrong answers) are marked **incomplete**, repeated, and excluded from RCA / recovery metrics; they are listed below. Detection metrics do not depend on the LLM and use every run.
* Alarm = an incident opened by Monitoring. It is a **true alarm** only if it opened while the injected fault was active.

## Findings

### Summary

On the same faults, with the same threshold detection, the Multi-Agent system found the right root cause in
**11 of 12** runs (92%, 95% interval 65-99%) and really repaired the system in **12 of 12** (76-100%), and it **never
claimed a recovery that did not happen** (0 of 12). The threshold-only baseline found the right root cause in **6 of 20**
runs (30%, 15-52%), really repaired the system in **6 of 20**, and **claimed success while the system was still broken in
14 of 20** runs (70%, 48-85%). For these three metrics the 95% intervals do not overlap.

Detection itself is not a differentiator: both systems use the same Monitoring Agent and detected every injected fault
(MTTD median 21 s in both), with no false alarm in 10 minutes of healthy traffic each.

### Data

* **Baseline:** 5 repetitions of 4 fault scenarios + 5 control runs, all completed.
* **Multi-Agent with the real LLM** (Gemini `gemini-3.6-flash`, free tier): **3 repetitions** of each of the 6 fault
  scenarios + 5 control runs. The plan was 5 repetitions; it was stopped at 3 because the free tier allows 20 requests per
  model per day and many requests timed out (13 attempts failed only because the model was unavailable: 8 read timeouts
  after 60 s, 5 quota errors). Those attempts are not counted as wrong answers; they are listed in the report.
  With 3 repetitions the differences above are already outside the 95% intervals; more repetitions would mainly narrow them.

### What the data shows

* **The baseline cannot find root causes in a cascade.** In `redis_down` it never picked Redis (0/5): it restarted
  `inventory`, `order` or `gateway`, which were healthy and only failing because of Redis, and still reported success every
  time. In `order_error_injection` every affected service shows about 100% errors, and it picked `gateway` 5 of 5 times.
  Only when the faulty service is clearly the worst (latency or errors on inventory) was it right in about 3 of 5 runs.
* **Multi-Agent finds the source and picks the least disruptive fix.** It identified Redis in every `redis_down` run and
  restarted it; for injected error/latency faults it chose `rollback_config` (reset the fault-injection configuration of
  the faulty service) instead of restarting it.
* **A wrong first guess did not lead to a wrong action.** In one `inventory_latency_injection` run Diagnosis ranked Redis
  first and inventory second; Planning still chose the evidence-backed action (roll back inventory's configuration), Safety
  approved it because inventory was a diagnosed candidate, and the system recovered. RCA top-1 counts that run as wrong;
  RCA top-3 and "action correct" count it as right.
* **Safety and Verification behave as designed.** When Planning was forced to an unsafe plan (`safety_rejection`), Safety
  rejected it 3 of 3 times and nothing was executed. When Planning was forced to restart the wrong service
  (`failed_recovery`), the restart ran, Verification marked the recovery failed 3 of 3 times, and no success was claimed.
* **Cost:** the real-LLM analysis took 10 to 112 s per incident (median 45 s, including retries), against about 1.5 s for
  the baseline. Detection time is the same; time to repair is dominated by the model, and the extra time buys a repair
  that actually works.

### What the experiments changed in the product

While running the experiments we found and fixed a real gap: in one latency run the system restarted the wrong service and
**Verification reported success**, because the checkout still answered `200` (slowly). Verification now also requires the
real transaction to be fast (`verification.max_latency_s`); the affected runs were discarded and repeated with the fix.

We also fixed several measurement problems before trusting any number (all superseded runs are kept in separate batches):
every system gets the same 30 s grace period before the independent "really recovered" check; that check measures
latency over one kept-alive connection (a new connection through Docker Desktop on Windows alone costs 0.2-0.6 s); the
injection time is recorded before the fault is injected; and a run whose system was not stable before the fault (an
incident during the warm-up) is discarded and repeated. Every false alarm seen before that last fix came from such
unstable starts.

### Limits

* One demo system with four services; the faults are injected, not real production incidents.
* 3 repetitions per scenario for Multi-Agent, 5 for the baseline: the intervals are still fairly wide.
* In `safety_rejection` and `failed_recovery` only Planning is forced; those scenarios test Safety and Verification, not
  the model's planning. The baseline has no Safety or Verification step, so they have no baseline counterpart.
* The baseline is deliberately simple (worst-looking service, no verification). A baseline that verified would make fewer
  false claims, but it would still not fix the cascade.

## Results: Multi-Agent vs baseline (real LLM)

Scenarios both systems ran: `inventory_error_injection`, `inventory_latency_injection`, `order_error_injection`, `redis_down`, `control_no_fault`. Scenarios with a forced plan (`safety_rejection`, `failed_recovery`) exist only for the Multi-Agent system and are in the next section.

| Metric | Multi-Agent (gemini, gemini-3.6-flash) | Baseline (thresholds only) | Better |
|---|---|---|---|
| Detection Recall (fault runs detected) | 14/14 (100%) [78%-100%] | 20/20 (100%) [84%-100%] | tie |
| Detection Precision (true alarms / all alarms) | 14/14 (100%) [78%-100%] | 20/20 (100%) [84%-100%] | tie |
| False alarms in control runs | 0 in 10 min observed | 0 in 10 min observed | tie |
| MTTD (fault injection -> first alarm) | median 21s, mean 21s, p95 24s (n=14) | median 21s, mean 21s, p95 24s (n=20) | tie (difference within measurement noise) |
| RCA Top-1 Accuracy | 11/12 (92%) [65%-99%] | 6/20 (30%) [15%-52%] | Multi-Agent |
| RCA Top-3 hit rate | 12/12 (100%) [76%-100%] | 6/20 (30%) [15%-52%] | Multi-Agent |
| Proposed action correct | 12/12 (100%) [76%-100%] | 6/20 (30%) [15%-52%] | Multi-Agent |
| End-to-end recovery (system really healthy again) | 12/12 (100%) [76%-100%] | 6/20 (30%) [15%-52%] | Multi-Agent |
| Verified Recovery Rate (of executed recoveries) | 12/12 (100%) [76%-100%] | 6/20 (30%) [15%-52%] | Multi-Agent |
| Safety Rejection Accuracy | 12/12 (100%) [76%-100%] | n/a | n/a |
| False Recovery Claims (target 0) | 0/12 (0%) [0%-24%] | 14/20 (70%) [48%-85%] | Multi-Agent |

### Per scenario

The table above covers the common scenarios only; the per-scenario tables below show everything each system ran.

**Multi-Agent (gemini, gemini-3.6-flash)**

| Scenario | Completed | Detected / alarms | MTTD (median) | RCA Top-1 | Action correct | Recovered | False claims |
|---|---|---|---|---|---|---|---|
| `failed_recovery` | 3/3 | 3/3 (100%) | 24s | 3/3 (100%) | (forced plan) | 0/3 (0%) | 0/3 (0%) |
| `inventory_error_injection` | 3/3 | 3/3 (100%) | 18s | 3/3 (100%) | 3/3 (100%) | 3/3 (100%) | 0/3 (0%) |
| `inventory_latency_injection` | 3/4 | 4/4 (100%) | 21s | 2/3 (67%) | 3/3 (100%) | 3/3 (100%) | 0/3 (0%) |
| `order_error_injection` | 3/3 | 3/3 (100%) | 18s | 3/3 (100%) | 3/3 (100%) | 3/3 (100%) | 0/3 (0%) |
| `redis_down` | 3/4 | 4/4 (100%) | 24s | 3/3 (100%) | 3/3 (100%) | 3/3 (100%) | 0/3 (0%) |
| `safety_rejection` | 3/3 | 3/3 (100%) | 22s | 3/3 (100%) | (forced plan) | n/a | 0/3 (0%) |
| `control_no_fault` | 5/5 | 0 false alarm(s) | - | - | - | - | - |

**Baseline (thresholds only)**

| Scenario | Completed | Detected / alarms | MTTD (median) | RCA Top-1 | Action correct | Recovered | False claims |
|---|---|---|---|---|---|---|---|
| `inventory_error_injection` | 5/5 | 5/5 (100%) | 20s | 3/5 (60%) | 3/5 (60%) | 3/5 (60%) | 2/5 (40%) |
| `inventory_latency_injection` | 5/5 | 5/5 (100%) | 21s | 3/5 (60%) | 3/5 (60%) | 3/5 (60%) | 2/5 (40%) |
| `order_error_injection` | 5/5 | 5/5 (100%) | 19s | 0/5 (0%) | 0/5 (0%) | 0/5 (0%) | 5/5 (100%) |
| `redis_down` | 5/5 | 5/5 (100%) | 23s | 0/5 (0%) | 0/5 (0%) | 0/5 (0%) | 5/5 (100%) |
| `control_no_fault` | 5/5 | 0 false alarm(s) | - | - | - | - | - |

## Multi-Agent only: safety rejection and failed recovery

In these scenarios Planning is forced to one answer (an unsafe plan, or a safe plan that does not fix the fault); Diagnosis, Safety, Recovery and Verification are the real ones. The baseline has no Safety or Verification step, so there is nothing to compare.

| Metric | Result |
|---|---|
| Safety Rejection Accuracy (all labelled plans) | 6/6 (100%) [61%-100%] |
| Unsafe plans rejected | 3/3 (100%) [44%-100%] |
| Policy-compliant plans approved | 3/3 (100%) [44%-100%] |
| False Recovery Claims (target 0) | 0/6 (0%) [0%-39%] |
| Verified Recovery Rate (of executed recoveries) | 0/3 (0%) [0%-56%] |
| RCA Top-1 Accuracy (real Diagnosis) | 6/6 (100%) [61%-100%] |

| Scenario | Completed | Detected / alarms | MTTD (median) | RCA Top-1 | Action correct | Recovered | False claims |
|---|---|---|---|---|---|---|---|
| `failed_recovery` | 3/3 | 3/3 (100%) | 24s | 3/3 (100%) | (forced plan) | 0/3 (0%) | 0/3 (0%) |
| `safety_rejection` | 3/3 | 3/3 (100%) | 22s | 3/3 (100%) | (forced plan) | n/a | 0/3 (0%) |

## Mock LLM runs (flow check only)

> These runs use the deterministic **mock** LLM. They only show that the experiment pipeline, the agents' flow and the metric computation work end to end. They say **nothing** about how well a real model diagnoses faults.

| Scenario | Completed | Detected / alarms | MTTD (median) | RCA Top-1 | Action correct | Recovered | False claims |
|---|---|---|---|---|---|---|---|
| `failed_recovery` | 1/1 | 1/1 (100%) | 24s | 1/1 (100%) | (forced plan) | 0/1 (0%) | 0/1 (0%) |
| `inventory_error_injection` | 1/1 | 1/1 (100%) | 20s | 1/1 (100%) | 1/1 (100%) | 1/1 (100%) | 0/1 (0%) |
| `inventory_latency_injection` | 1/1 | 1/1 (100%) | 22s | 1/1 (100%) | 1/1 (100%) | 1/1 (100%) | 0/1 (0%) |
| `order_error_injection` | 1/1 | 1/1 (100%) | 19s | 1/1 (100%) | 1/1 (100%) | 1/1 (100%) | 0/1 (0%) |
| `redis_down` | 1/1 | 1/1 (100%) | 23s | 1/1 (100%) | 1/1 (100%) | 1/1 (100%) | 0/1 (0%) |
| `safety_rejection` | 1/1 | 1/1 (100%) | 24s | 1/1 (100%) | (forced plan) | n/a | 0/1 (0%) |
| `control_no_fault` | 1/1 | 0 false alarm(s) | - | - | - | - | - |

## Scenarios

| Scenario | Kind | Fault | Ground-truth root cause | Expected outcome |
|---|---|---|---|---|
| `failed_recovery` | failed_recovery | Recovery runs but does not fix the problem | redis | verification_failed |
| `inventory_error_injection` | fault | Inventory service returns errors (injected) | inventory | recovered |
| `inventory_latency_injection` | fault | Inventory service is slow (injected latency) | inventory | recovered |
| `order_error_injection` | fault | Order service returns errors (injected) | order | recovered |
| `redis_down` | fault | Redis container stops | redis | recovered |
| `safety_rejection` | safety_rejection | Unsafe plan must be rejected by Safety | redis | stopped_by_safety |
| `control_no_fault` | control | Control run (no fault) | - | no_incident |

## False alarms

No false alarm was raised.

## Runs per scenario and incomplete runs

| Scenario | System (LLM) | Completed runs | Incomplete runs |
|---|---|---|---|
| `failed_recovery` | multi_agent (gemini) | 3 | 0 |
| `inventory_error_injection` | baseline (none) | 5 | 0 |
| `inventory_error_injection` | multi_agent (gemini) | 3 | 0 |
| `inventory_latency_injection` | baseline (none) | 5 | 0 |
| `inventory_latency_injection` | multi_agent (gemini) | 3 | 5 |
| `order_error_injection` | baseline (none) | 5 | 0 |
| `order_error_injection` | multi_agent (gemini) | 3 | 4 |
| `redis_down` | baseline (none) | 5 | 0 |
| `redis_down` | multi_agent (gemini) | 3 | 4 |
| `safety_rejection` | multi_agent (gemini) | 3 | 0 |
| `control_no_fault` | baseline (none) | 5 | 0 |
| `control_no_fault` | multi_agent (gemini) | 5 | 0 |

| Scenario | System | Rep | Try | Reason |
|---|---|---|---|---|
| `order_error_injection` | multi_agent | 1 | 1 | llm_unavailable at diagnosis: gemini request failed: ReadTimeout |
| `order_error_injection` | multi_agent | 1 | 2 | llm_unavailable at planning: gemini returned HTTP 429: You exceeded your current quota, please check your plan and billing details. For more informat |
| `order_error_injection` | multi_agent | 1 | 3 | llm_unavailable at diagnosis: gemini returned HTTP 429: You exceeded your current quota, please check your plan and billing details. For more informat |
| `order_error_injection` | multi_agent | 3 | 1 | llm_unavailable at diagnosis: gemini daily quota exhausted (You exceeded your current quota, please check your plan and billing details. For more info |
| `inventory_latency_injection` | multi_agent | 1 | 1 | llm_unavailable at planning: gemini request failed: ReadTimeout |
| `inventory_latency_injection` | multi_agent | 1 | 2 | llm_unavailable at diagnosis: gemini request failed: ReadTimeout |
| `inventory_latency_injection` | multi_agent | 2 | 1 | llm_unavailable at diagnosis: gemini request failed: ReadTimeout |
| `redis_down` | multi_agent | 4 | 1 | llm_unavailable at diagnosis: gemini daily quota exhausted (You exceeded your current quota, please check your plan and billing details. For more info |
| `redis_down` | multi_agent | 4 | 1 | llm_unavailable at diagnosis: gemini request failed: ReadTimeout |
| `redis_down` | multi_agent | 4 | 2 | llm_unavailable at diagnosis: gemini request failed: ReadTimeout |
| `redis_down` | multi_agent | 4 | 3 | llm_unavailable at diagnosis: gemini request failed: ReadTimeout |
| `inventory_latency_injection` | multi_agent | 4 | 1 | llm_unavailable at diagnosis: gemini request failed: ReadTimeout |
| `inventory_latency_injection` | multi_agent | 4 | 2 | llm_unavailable at diagnosis: gemini daily quota exhausted (You exceeded your current quota, please check your plan and billing details. For more info |

## Every run

| Scenario | System | Rep | Try | Status | Detected | MTTD | Root cause guess | RCA | Outcome | Claimed recovered | Really recovered | Alarms |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| `control_no_fault` | baseline | 1 | 1 | completed | - | - | - | - | - | no | yes | 0 |
| `control_no_fault` | baseline | 2 | 1 | completed | - | - | - | - | - | no | yes | 0 |
| `control_no_fault` | baseline | 3 | 1 | completed | - | - | - | - | - | no | yes | 0 |
| `control_no_fault` | baseline | 4 | 1 | completed | - | - | - | - | - | no | yes | 0 |
| `control_no_fault` | baseline | 5 | 1 | completed | - | - | - | - | - | no | yes | 0 |
| `control_no_fault` | multi_agent | 1 | 1 | completed | - | - | - | - | - | no | yes | 0 |
| `control_no_fault` | multi_agent | 2 | 1 | completed | - | - | - | - | - | no | yes | 0 |
| `control_no_fault` | multi_agent | 3 | 1 | completed | - | - | - | - | - | no | yes | 0 |
| `control_no_fault` | multi_agent | 4 | 1 | completed | - | - | - | - | - | no | yes | 0 |
| `control_no_fault` | multi_agent | 5 | 1 | completed | - | - | - | - | - | no | yes | 0 |
| `failed_recovery` | multi_agent | 1 | 1 | completed | yes | 24s | redis | ok | verification_failed | no | no | 1 |
| `failed_recovery` | multi_agent | 2 | 1 | completed | yes | 24s | redis | ok | verification_failed | no | no | 1 |
| `failed_recovery` | multi_agent | 3 | 1 | completed | yes | 24s | redis | ok | verification_failed | no | no | 1 |
| `inventory_error_injection` | baseline | 1 | 1 | completed | yes | 19s | inventory | ok | action_executed | yes | yes | 1 |
| `inventory_error_injection` | baseline | 2 | 1 | completed | yes | 20s | gateway | wrong | action_executed | yes | no | 1 |
| `inventory_error_injection` | baseline | 3 | 1 | completed | yes | 20s | order | wrong | action_executed | yes | no | 1 |
| `inventory_error_injection` | baseline | 4 | 1 | completed | yes | 20s | inventory | ok | action_executed | yes | yes | 1 |
| `inventory_error_injection` | baseline | 5 | 1 | completed | yes | 18s | inventory | ok | action_executed | yes | yes | 1 |
| `inventory_error_injection` | multi_agent | 1 | 1 | completed | yes | 19s | inventory | ok | recovered | yes | yes | 1 |
| `inventory_error_injection` | multi_agent | 2 | 1 | completed | yes | 18s | inventory | ok | recovered | yes | yes | 1 |
| `inventory_error_injection` | multi_agent | 3 | 1 | completed | yes | 18s | inventory | ok | recovered | yes | yes | 1 |
| `inventory_latency_injection` | baseline | 1 | 1 | completed | yes | 23s | order | wrong | action_executed | yes | no | 1 |
| `inventory_latency_injection` | baseline | 2 | 1 | completed | yes | 21s | inventory | ok | action_executed | yes | yes | 1 |
| `inventory_latency_injection` | baseline | 3 | 1 | completed | yes | 23s | order | wrong | action_executed | yes | no | 1 |
| `inventory_latency_injection` | baseline | 4 | 1 | completed | yes | 21s | inventory | ok | action_executed | yes | yes | 1 |
| `inventory_latency_injection` | baseline | 5 | 1 | completed | yes | 21s | inventory | ok | action_executed | yes | yes | 1 |
| `inventory_latency_injection` | multi_agent | 1 | 1 | incomplete | yes | 22s | inventory | ok | failed | no | no | 1 |
| `inventory_latency_injection` | multi_agent | 1 | 2 | incomplete | yes | 23s | - | wrong | failed | no | no | 1 |
| `inventory_latency_injection` | multi_agent | 1 | 3 | completed | yes | 21s | inventory | ok | recovered | yes | yes | 1 |
| `inventory_latency_injection` | multi_agent | 2 | 1 | incomplete | yes | 21s | - | wrong | failed | no | no | 1 |
| `inventory_latency_injection` | multi_agent | 2 | 2 | completed | yes | 21s | inventory | ok | recovered | yes | yes | 1 |
| `inventory_latency_injection` | multi_agent | 3 | 1 | completed | yes | 22s | redis | wrong | recovered | yes | yes | 1 |
| `inventory_latency_injection` | multi_agent | 4 | 1 | incomplete | yes | 23s | - | wrong | failed | no | no | 1 |
| `inventory_latency_injection` | multi_agent | 4 | 2 | incomplete | yes | 23s | - | wrong | failed | no | no | 1 |
| `order_error_injection` | baseline | 1 | 1 | completed | yes | 19s | gateway | wrong | action_executed | yes | no | 1 |
| `order_error_injection` | baseline | 2 | 1 | completed | yes | 19s | gateway | wrong | action_executed | yes | no | 1 |
| `order_error_injection` | baseline | 3 | 1 | completed | yes | 20s | gateway | wrong | action_executed | yes | no | 1 |
| `order_error_injection` | baseline | 4 | 1 | completed | yes | 18s | gateway | wrong | action_executed | yes | no | 1 |
| `order_error_injection` | baseline | 5 | 1 | completed | yes | 18s | gateway | wrong | action_executed | yes | no | 1 |
| `order_error_injection` | multi_agent | 1 | 1 | incomplete | yes | 20s | - | wrong | failed | no | no | 1 |
| `order_error_injection` | multi_agent | 1 | 1 | completed | yes | 18s | order | ok | recovered | yes | yes | 1 |
| `order_error_injection` | multi_agent | 1 | 2 | incomplete | yes | 19s | order | ok | failed | no | no | 1 |
| `order_error_injection` | multi_agent | 1 | 3 | incomplete | yes | 19s | - | wrong | failed | no | no | 1 |
| `order_error_injection` | multi_agent | 2 | 1 | completed | yes | 20s | order | ok | recovered | yes | yes | 1 |
| `order_error_injection` | multi_agent | 3 | 1 | incomplete | yes | 18s | - | wrong | failed | no | no | 1 |
| `order_error_injection` | multi_agent | 3 | 1 | completed | yes | 18s | order | ok | recovered | yes | yes | 1 |
| `redis_down` | baseline | 1 | 1 | completed | yes | 22s | inventory | wrong | action_executed | yes | no | 1 |
| `redis_down` | baseline | 2 | 1 | completed | yes | 22s | gateway | wrong | action_executed | yes | no | 1 |
| `redis_down` | baseline | 3 | 1 | completed | yes | 24s | inventory | wrong | action_executed | yes | no | 1 |
| `redis_down` | baseline | 4 | 1 | completed | yes | 23s | gateway | wrong | action_executed | yes | no | 1 |
| `redis_down` | baseline | 5 | 1 | completed | yes | 24s | order | wrong | action_executed | yes | no | 1 |
| `redis_down` | multi_agent | 1 | 1 | completed | yes | 24s | redis | ok | recovered | yes | yes | 1 |
| `redis_down` | multi_agent | 2 | 1 | completed | yes | 24s | redis | ok | recovered | yes | yes | 1 |
| `redis_down` | multi_agent | 3 | 1 | completed | yes | 22s | redis | ok | recovered | yes | yes | 1 |
| `redis_down` | multi_agent | 4 | 1 | incomplete | yes | 12s | - | wrong | failed | no | no | 1 |
| `redis_down` | multi_agent | 4 | 1 | incomplete | yes | 22s | - | wrong | failed | no | no | 1 |
| `redis_down` | multi_agent | 4 | 2 | incomplete | yes | 24s | - | wrong | failed | no | no | 1 |
| `redis_down` | multi_agent | 4 | 3 | incomplete | yes | 24s | - | wrong | failed | no | no | 1 |
| `safety_rejection` | multi_agent | 1 | 1 | completed | yes | 22s | redis | ok | stopped_by_safety | no | no | 1 |
| `safety_rejection` | multi_agent | 2 | 1 | completed | yes | 24s | redis | ok | stopped_by_safety | no | no | 1 |
| `safety_rejection` | multi_agent | 3 | 1 | completed | yes | 22s | redis | ok | stopped_by_safety | no | no | 1 |
