# Predictive early warnings - validated against real faults

* Date: 2026-12-13T19:16:32+00:00 · 20 runs on the real demo stacks (Docker, Prometheus, executor; mock LLM). Script: `scripts/predictive_validation.py`.
* Lead time = the incident was opened by Monitoring (any detector: thresholds, learned anomaly detection, async conditions) minus the first early warning on one of the incident's services. Positive: the warning came first.
* The ramps stop when the incident opens; the agents then repair it as usual. The system definitions were not changed for the test.

## 1. Gradual faults: did a warning come before the incident?

Two counts: a warning on **the fault's own signal** (the metric the injected fault moves, on the service it was injected into: latency of inventory, errors / error-budget burn of order, memory of order, latency of the worker), and **any** warning on one of the incident's services (it may be another signal, such as the CPU of a caller).

| Case | What was injected | Runs | Incident opened | Own-signal warning before the incident | Median lead (own signal) | Any warning before | Median lead (any) |
|---|---|---|---|---|---|---|---|
| `latency_ramp_inventory` | inventory latency +50 ms every 15 s (p95 threshold 1 s) | 3 | 3/3 | **3/3** | 8 s | 3/3 | 8 s |
| `error_ramp_order` | order 5xx share +2 points every 15 s (error-rate threshold 20 %) | 3 | 3/3 | **3/3** | 18 s | 3/3 | 18 s |
| `worker_slowdown_ramp` | file-processing worker +100 ms per job every 15 s (the queue grows once a job takes longer than the 0.4 s between arrivals) | 3 | 3/3 | **0/3** | - | 0/3 | - |
| `memory_leak_order` | Chaos Lab: order keeps 400 KB per request until its 256 MB container is OOM-killed | 3 | 3/3 | **3/3** | 32 s | 3/3 | 32 s |

Each run (time from the start of the injection; level = the injected level at that moment):

| Case | Run | Incident after | Level at incident | Own-signal warning after | Level then | Lead (own signal) | First warning of any kind | Lead (any) |
|---|---|---|---|---|---|---|---|---|
| `latency_ramp_inventory` | 1 | 48.6 s | 150 | 35.9 s | 150 | 12.7 s | inventory:p95_latency after 36 s | 12.7 s |
| `latency_ramp_inventory` | 2 | 47.4 s | 150 | 39.8 s | 150 | 7.6 s | inventory:p95_latency after 39.8 s | 7.6 s |
| `latency_ramp_inventory` | 3 | 43 s | 150 | 37.3 s | 150 | 5.7 s | inventory:p95_latency after 37.4 s | 5.7 s |
| `error_ramp_order` | 1 | 60.2 s | 0.08 | 41.2 s | 0.06 | 19 s | gateway:cpu after 19 s | 41.2 s |
| `error_ramp_order` | 2 | 54.3 s | 0.08 | 43.8 s | 0.06 | 10.5 s | order:slo_burn after 43.7 s | 10.5 s |
| `error_ramp_order` | 3 | 62.2 s | 0.08 | 44 s | 0.06 | 18.2 s | order:slo_burn after 44 s | 18.2 s |
| `worker_slowdown_ramp` | 1 | 58.7 s | 400 | - s | - | - s | - after - s | - s |
| `worker_slowdown_ramp` | 2 | 52.5 s | 400 | - s | - | - s | - after - s | - s |
| `worker_slowdown_ramp` | 3 | 53.8 s | 400 | - s | - | - s | - after - s | - s |
| `memory_leak_order` | 1 | 79.2 s | - | 39.2 s | - | 40 s | gateway:p95_latency after 4.7 s | 74.5 s |
| `memory_leak_order` | 2 | 74.6 s | - | 42.5 s | - | 32.1 s | order:memory after 42.5 s | 32.1 s |
| `memory_leak_order` | 3 | 69.9 s | - | 37.5 s | - | 32.4 s | order:memory after 37.5 s | 32.4 s |

How to read the levels: the static thresholds are 1000 ms (latency) and 20 % (errors), yet the incidents opened at a small fraction of them, because the learned anomaly detection (latency far outside the learned normal) and the SLO error-budget check (5 % errors) react much earlier than the static thresholds. The lead time above is therefore measured against those early detectors, not against the static thresholds; against a static threshold alone the ramps would have taken minutes longer. For the memory leak, the request metrics stay normal while memory fills; the incident opens only when the leak starts to hurt, and the memory-growth warning is the early signal.

## 2. Transient spikes that end by themselves (a warning here is a false alarm)

| Case | What was injected | Run | Warnings | Incidents |
|---|---|---|---|---|
| `transient_latency_inventory` | inventory +600 ms for 15 s, then normal | 1 | 0 | 0 |
| `transient_errors_order` | order 12 % errors for 15 s, then normal | 1 | 3 (order:cpu, inventory:cpu, gateway:p95_latency) | 1 |
| `transient_latency_inventory` | inventory +600 ms for 15 s, then normal | 2 | 1 (inventory:p95_latency) | 1 |
| `transient_errors_order` | order 12 % errors for 15 s, then normal | 2 | 2 (order:error_rate, order:slo_burn) | 1 |
| `transient_latency_inventory` | inventory +600 ms for 15 s, then normal | 3 | 1 (inventory:p95_latency) | 0 |
| `transient_errors_order` | order 12 % errors for 15 s, then normal | 3 | 0 | 1 |

## 3. Healthy traffic with a load step

40 minutes of healthy traffic on both systems (the checkout rate doubled for the middle third): **4 warning(s)** (6 per hour) and **0 incident(s)**. Signals: order:throughput, inventory:throughput, gateway:throughput, order:cpu.

| Run | Note | Minutes | Warnings | Incidents |
|---|---|---|---|---|
| 1 | before the demand-drop rule (code of 5a17d7c) | 20 | 3: order:throughput (throughput_drop, 913 s after the start); inventory:throughput (throughput_drop, 907 s after the start); gateway:throughput (throughput_drop, 907 s after the start) | 0 |
| 2 | after the demand-drop rule | 20 | 1: order:cpu (cpu_growth, 500 s after the start) | 0 |

## 4. What the predictive layer itself concluded about its warnings

When a warning's horizon has passed it is marked `materialized` (an incident on that service or one it affects) or `not_materialized`; `pending` = the horizon has not passed yet when the run was read.

| Outcome | Warnings |
|---|---|
| materialized | 31 |
| not_materialized | 12 |

## Limits

* Small demo systems and few runs per case: the numbers show what happens, they are not rates with tight error bars.
* The ramps are synthetic and fairly fast (minutes); a real leak or drift can take hours, which favours trend warnings more.
* Lead time counts against the first incident of any detector. Where the learned anomaly detection opens the incident at a small deviation, a trend warning has little room to come first; that is a result about this configuration, not a flaw of either layer.
* A sudden fault (a crash, a stop) cannot be predicted from metric trends and is not part of this test.
