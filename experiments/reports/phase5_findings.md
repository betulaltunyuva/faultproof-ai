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
