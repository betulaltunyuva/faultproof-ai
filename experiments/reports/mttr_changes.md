## What was changed between the two runs

The baseline showed where the time goes: after detection (~22 s), the **simulation** was the longest stage (26 s median, up to 67 s), followed by **verification** (17.5 s). Changes:

1. **Candidate plans are simulated side by side** (`Simulator.run`, up to `simulation.max_parallel`; commerce: 1 → 3). Each plan has its own sandbox, so the plans are independent. Sandbox ports are now reserved while a sandbox exists, so two sandboxes never get the same port. In rounds with two plans the stage went from the sum of the plans to about the slowest plan (see the table below). The same plan is still selected.
2. **Monitoring checks every 5 s instead of every 10 s** (`monitoring.interval_s`, commerce; Prometheus scrapes every 5 s). The confirming second check comes 5 s after the first, not 10 s. The thresholds, the 30 s window and the two confirming checks are unchanged.
3. **Tried and rejected: shorter verification waits** (`verification.settle_s` 3 → 1, `interval_s` 2 → 1). In the first attempt of the "after" run the SLO check then started while the services were still reconnecting. It read those errors as an SLO breach, called the recovery only partial, and the agents restarted healthy services in a second round (`redis_down`: 3 extra restarts). Verification even got longer (≈ 26 s instead of 17.5 s). That attempt was stopped and the old values restored. The numbers below are from a clean re-run. Verification stays at 17.5 s on purpose: it is what keeps a false "recovered" out.

In both runs every scenario recovered (12/12), and in every run the same recovery action was executed as before.
