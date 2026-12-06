# Feature 7 – Zero-Code Agent Transfer (third system: File Processing)

## The system
`demo-apps/fileproc/` (synthetic files only): **API** (`POST /files`, `/process-test`, `/health`) → **Redis queue** → **File Worker** → **Result Service**.
Everything the agents know about it is in `systems/file_processing.yaml` (services, dependencies, SLO targets, safety/risk policy, verification, simulation).
Deployment: `compose.fileproc.yaml` (run), `compose.sim.fileproc.yaml` (throw-away copy for the Counterfactual Simulator), a Prometheus job, 5 Chaos Lab scenarios
(`experiments/lab_scenarios/fileproc_*.yaml`: worker crash, queue down, API latency, worker running but jobs failing, two simultaneous faults).

Differences from the other systems: three HTTP services + one datastore; the worker is a queue consumer (its health = heartbeat; job metrics are labelled route `process_file`);
a "success" needs the whole chain (API → queue → worker → result service); restarting the queue is HIGH risk (human approval), restarting the worker is not;
SLO targets are per system (p95 0.5 s, worker 0.3 s).

## Zero-code proof (`scripts/zero_code_check.py`)
* `snapshot` (taken before the integration, `docs/zero_code_baseline.json`): sha256 of 80 core files (agents, slo, durability, simulation, tools, adapters, schemas, security, chaos, api, main, executor).
* `verify`: diff against the snapshot + scan of `backend/app` and `recovery-executor` for any identifier of the third system (system id, container names, literals).
  Result: **0 hardcoded identifiers**. **8 files changed – all declared** in `docs/zero_code_declared_changes.json`: one general-purpose fix (see below). Nothing else in the agents changed. The check fails on any undeclared change.
* Executor: its allow-list is read from `systems/*.yaml`, so the new containers were allowed without a code change.
* Test: `backend/tests/test_zero_code_transfer.py` (15) runs the check.

### The one adapter change (honest disclosure): system-scoped Prometheus queries
A real run exposed a bug that is *not* specific to this system: all queries aggregated `by (service)` over the whole Prometheus. Two systems with the same service ids
(`api`, `worker` in notification and file processing) were mixed – the diagnosis of the third system named a stale `dependency_up{worker,queue}=0` of the *notification* system (its queue
had been stopped for 15 h) as root cause. Fix: `PrometheusClient.for_system()` restricts known metrics to `{system="<system_id>"}` (the label every scrape job already has);
`prometheus_system_label: null` in a YAML turns it off. Used by monitoring, diagnosis, verification, SLO, history. Unit-tested.

## Real support level per feature
| Feature | Level | Evidence |
|---|---|---|
| Monitoring | **works** | real Prometheus, health + SLO breach detection (mttd 20–24 s) – real Docker |
| RCA | **works, with a limit** | worker named as top candidate in both real scenarios; for a *stopped* worker the hypothesis test stayed inconclusive (no own logs/metrics) |
| Multi-fault | works in mock; real run of `fileproc_two_faults` **not done** | mock tests; the earlier (mixed-metrics) real incident did split 2 faults (queue, worker) |
| Strategy | works | real incident: plan P1 scored/risk-rated |
| Safety | **works** | unsafe/foreign/unknown targets rejected (mock tests); real: inconclusive diagnosis → no action |
| Recovery | works (real) | `fileproc_worker_stuck`: rollback of the injected config, **recovered** |
| Verification + SLO | **works** (real) | healthy → FULLY_RECOVERED (17 requests, p95 74 ms); +1.2 s latency → not recovered |
| Human approval | works (real) | queue restart (HIGH) waited for a person (`awaiting_approval`, nobody approved in the script) |
| Counterfactual Simulator | works (real, once) | sandbox of 4 services created from `compose.sim.fileproc.yaml`, plan "restart queue → restart worker" simulated RECOVERED |
| Crash-proof orchestration | works (real: run state `awaiting_approval` visible) | no kill/restart done on this system |
| Memory | not tested on this system | – |
| Chaos Lab | works | scenarios loaded and executed through the dashboard API, system left clean/healthy |

## Real Docker results (mock LLM, one run each – NOT a benchmark)
| Scenario | Outcome | Note |
|---|---|---|
| `fileproc_worker_stuck` (jobs fail) | **recovered** | RCA hit, verification passed, system clean |
| `fileproc_worker_crash` (worker container stopped) | **blocked_by_safety** | RCA hit; Safety refused because the diagnosis was inconclusive – conservative, correct per policy, but no recovery. Run twice, same result |
| first run (before the scoping fix) | no recovery | wrong root cause "queue" from the other system's metric; ended waiting for approval of a queue restart (timeout) |
Not run on real Docker: `fileproc_queue_down`, `fileproc_api_latency`, `fileproc_two_faults`. No real Gemini anywhere.

## Frontend
System selector (Commerce, Notification, File Processing) existed; polls are keyed by system id. Leak found and fixed: the approvals list and the "agent runs" strip showed
items of *all* systems; they are now filtered to the incidents of the selected system. Build passes.

## Limits
* The mock LLM was used; RCA quality with Gemini on this system is untested.
* Stopped worker → inconclusive diagnosis (design limit: nothing to measure on a dead process).
* The simulator ran once on the third system.
