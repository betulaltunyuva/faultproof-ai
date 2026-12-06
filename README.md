# FaultProof AI

**Multi-Agent Autonomous Failure Diagnosis & Verified Recovery Platform**

> **Detect. Diagnose. Recover. Verify.**

When a microservice system breaks, FaultProof AI does not just restart something and hope.
A team of specialised agents **finds the root cause with evidence**, **proposes** a fix, has the fix
checked by an **independent, rule-based safety policy**, applies it through a **locked-down executor**,
and then **verifies with a real transaction** that the system actually works again — instead of just
claiming it does.

The agents are **sector-independent**: services, dependencies, thresholds and allowed actions come from
a YAML system definition, not from the agent code.

---

## Why

Automatic remediation usually fails in two quiet ways:

1. **It fixes the wrong thing.** In a cascade every service looks broken; restarting the "worst-looking"
   one often hits a healthy service that is only failing because of something further down.
2. **It declares victory too early.** "The restart command succeeded" is not the same as "the system works".

FaultProof AI's core idea is **evidence-driven recovery with independent safety and verification**.
It is built to show three outcomes, all on a running system:

| Outcome | What happens |
|---|---|
| **Successful recovery** | The agents find the root cause, Safety approves, the fix is applied and Verification confirms the real checkout works again. |
| **Unsafe action blocked** | Planning proposes an unsuitable action; the Safety Agent rejects it and nothing is executed. |
| **Failed recovery caught** | An action runs but the failure persists; Verification marks it failed (no false success), and a new attempt is made only if it is safe. |

---

## Architecture

```mermaid
flowchart TB
    UI[Dashboard - React + TypeScript]
    YAML[["systems/*.yaml: services, dependencies,<br/>thresholds, safety policies"]]

    subgraph FP["FaultProof AI backend (FastAPI)"]
        direction TB
        MON["Monitoring Agent<br/>(thresholds)"]
        ORC{{"Orchestrator (LangGraph)"}}
        DIA["Diagnosis Agent<br/>(LLM + evidence + NetworkX)"]
        PLA["Planning Agent<br/>(LLM)"]
        SAF["Safety Agent<br/>(rules only)"]
        REC[Recovery Agent]
        VER["Verification Agent<br/>(health + real transaction)"]
        DB[("SQLite: incidents,<br/>agent decisions")]
        MON -- opens incident --> ORC
        ORC --> DIA --> PLA --> SAF
        SAF -- approved --> REC --> VER
    end

    EXE["recovery-executor<br/>(the only component with Docker access)"]

    subgraph SYS["Monitored system (demo: commerce microservices)"]
        direction LR
        GW[gateway] --> ORD[order] --> INV[inventory] --> RD[(redis)]
    end

    PROM[(Prometheus)]

    UI -- REST API --> FP
    YAML --> FP
    YAML --> EXE
    FP --> DB
    SYS -- metrics --> PROM --> MON
    SYS -- health and logs --> MON
    REC -- typed request --> EXE
    EXE -- "restart / rollback config" --> SYS
    VER -- checks --> SYS
```

### The seven agents

| Agent | Role | How it decides |
|---|---|---|
| **Orchestrator** | Runs the incident workflow, passes each agent's output to the next, records every step by incident id, bounds retries. | LangGraph state machine |
| **Monitoring** | Reads error rate, p95 latency and health from Prometheus and health checks; opens an incident only after consecutive bad checks; resolves it after consecutive clean checks. | Thresholds from YAML |
| **Diagnosis** | Ranks root-cause candidates from logs, metrics and the dependency graph. Every claim cites **evidence ids** (e.g. `inventory-LOG-11`, `metric:inventory:dependency_up:redis`) and lists its **uncertainties**. Citing evidence that was not collected rejects the output. | LLM (Gemini) + NetworkX |
| **Planning** | Proposes recovery options (restart, roll back a test/fault configuration, or deliberately do nothing) and records whether each is allowed for the target service. It never executes anything. | LLM |
| **Safety** | Checks the proposed action against predefined policies; fails closed. | **Rules only — the LLM has no say** |
| **Recovery** | Forwards an approved action to the recovery executor. No shell, no Docker access. | — |
| **Verification** | Re-runs health checks and the **real checkout transaction** (status *and* latency) until it passes several times in a row or times out. A recovery that did not remove the failure is never reported as a success. | Health + transaction checks |

All agents share one **`IncidentState`** (validated with Pydantic, stored in SQLite):

```json
{
  "incident_id": "INC-001",
  "system_id": "commerce-demo",
  "affected_services": ["gateway", "order", "inventory"],
  "symptoms": ["inventory: dependency 'redis' unreachable (dependency_up=0)", "..."],
  "root_cause_candidates": [
    {"service": "redis", "reason": "...", "evidence_ids": ["inventory-LOG-11", "metric:inventory:dependency_up:redis"]}
  ],
  "proposed_action": {"type": "restart", "target": "demo-redis"},
  "safety_decision": "approved",
  "recovery_status": "executed",
  "verification_status": "passed"
}
```

### What happens when something breaks

```mermaid
flowchart TD
    F[Failure in a microservice] --> M[Monitoring Agent]
    M --> D[Diagnosis Agent]
    D --> P[Planning Agent]
    P --> S{Safety Agent:<br/>is it safe?}
    S -- No --> STOP[Stop the intervention and report]
    S -- Yes --> R[Recovery Agent]
    R --> V[Verification Agent]
    V --> OK{Is the system<br/>really fixed?}
    OK -- Yes --> REC[Record success and evidence]
    OK -- No --> RETRY{Is a new attempt safe?}
    RETRY -- Yes --> D
    RETRY -- No --> STOP
```

The number of analysis attempts and recovery attempts is limited in the YAML, so the loop always ends.

---

## Safety by design

Defence in depth — the LLM can *suggest*, it can never *act*:

1. **Rule-based Safety Agent.** An action is approved only if every policy passes: the action type is permitted,
   it is in the target service's `allowed_actions`, the service is not protected, the container is a managed demo
   container, the diagnosis has evidence, the target is one of the diagnosed candidates, and the recovery attempt
   limit is not reached. If anything cannot be verified, it **rejects** (fails closed). Every rule and its result
   is recorded.
2. **Separate recovery executor.** The only process that talks to Docker (Python Docker SDK). It accepts only typed
   JSON requests (`restart`, `rollback_config`, `no_action`), **re-checks the allow-list and the
   `faultproof.managed=true` label itself**, has no endpoint that runs commands, refuses non-JSON requests and
   writes every request — including rejected ones — to an audit log.
3. **Evidence checks.** Diagnosis output must cite evidence that was actually collected; invalid or incomplete LLM
   output never reaches the next agent.
4. **Independent verification.** Success means "the real transaction works and is fast again", not "the command ran".

```yaml
# systems/commerce.yaml (excerpt)
safety:
  allowed_action_types: [restart, rollback_config]
  protected_services: []
  require_managed_container: true
  require_evidence: true
  require_target_in_candidates: true
  max_recovery_attempts: 2
```

---

## Sector-independent by configuration

Nothing in the agent code is specific to the demo shop. A system is described in `systems/*.yaml`:

```yaml
system_id: commerce-demo
services:
  - id: inventory
    container: demo-inventory
    health_url: http://127.0.0.1:8102/health
    logs_url: http://127.0.0.1:8102/logs
    dependencies: [redis]
    allowed_actions: [restart, rollback_config]
  - id: redis
    kind: datastore
    container: demo-redis
    allowed_actions: [restart]
verification:
  endpoint: http://127.0.0.1:8100/checkout-test
  expected_status: 200
  max_latency_s: 1.0
```

To watch another HTTP + Docker application, write another file like this one. (Systems with other kinds of
metrics or recovery mechanisms may need a new adapter.)

---

## Experiments

FaultProof AI is evaluated with repeatable fault experiments, not a single demo run
(see [`experiments/README.md`](experiments/README.md)):

- **Scenarios with ground truth:** Redis down, error injection on inventory / order, latency injection on inventory,
  an unsafe plan that must be rejected, a recovery that must be caught as failed, and no-fault control runs.
  The start time and the real root cause of every fault are recorded.
- **Baseline:** a threshold-only system with the same detection that restarts the worst-looking service and
  declares success without verification.
- **Metrics:** detection precision and recall, RCA top-1 accuracy, MTTD, verified recovery rate, safety rejection
  accuracy and **false recovery claims** — with 95% Wilson intervals.
- **Fair measurement:** whether a system *really* recovered is decided by an independent check (real checkouts, status
  and latency), with the same grace period for every system; runs that start on a not-yet-stable system are discarded
  and repeated.

### Results

Same faults, same threshold detection. Multi-Agent with Gemini (`gemini-3.6-flash`, 3 repetitions per scenario)
vs. the threshold-only baseline (5 repetitions); `k/n (percent) [95% Wilson interval]`:

> **Which version was measured:** these runs used the agents as of commit `72d4f69`, i.e. **before** the
> [advanced features](#advanced-features) (hypothesis testing, incident memory, traces as evidence, risk levels,
> deterministic fallback) were added. Several of those are now on by default in `systems/commerce.yaml`; they have been
> exercised with the mock LLM on Docker but **not re-measured with the real model**, so the numbers below describe the
> earlier pipeline, not necessarily the current one.

| Metric | Multi-Agent | Baseline |
|---|---|---|
| Detection recall | 14/14 (100%) | 20/20 (100%) |
| False alarms in control runs | 0 | 0 |
| MTTD (median) | 21 s | 21 s |
| **RCA top-1 accuracy** | **11/12 (92%) [65-99%]** | 6/20 (30%) [15-52%] |
| **System really recovered** | **12/12 (100%) [76-100%]** | 6/20 (30%) [15-52%] |
| **False recovery claims** (target 0) | **0/12 (0%) [0-24%]** | 14/20 (70%) [48-85%] |
| Unsafe plans rejected by Safety | 3/3 | n/a |
| Failed recoveries caught by Verification | 3/3 | n/a |

- In **Redis down**, the baseline never found Redis (0/5): it restarted healthy services that were only failing because
  of Redis, and reported success every time. Multi-Agent found Redis and fixed it in every run.
- Detection is the same for both (same Monitoring Agent); the difference is in **diagnosis, choice of action and
  verification**. The price is analysis time: median 45 s per incident with the LLM vs. about 1.5 s for the baseline.
- The experiments also caught a real gap: a latency fault was reported as fixed because the checkout still answered `200`.
  Verification now also requires the transaction to be fast (`verification.max_latency_s`).

Full report with every run, the limits and the measurement fixes:
[`experiments/reports/phase5_report.md`](experiments/reports/phase5_report.md).

---

## Advanced features

Seven features were added on top of the seven agents. Each one is switched by configuration (`systems/*.yaml` or an
environment variable), is covered by unit tests with fakes, and, where it touches Docker, by a separate, explicitly named
integration command. The *Verified* column of the table at the end says exactly what was checked how.

### 1. Chaos Lab (dashboard tab *Chaos Lab*)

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

### 2. Evidence-based hypothesis testing (Diagnosis)

With `analysis.hypothesis_testing: true` the Diagnosis Agent no longer trusts the model's ranking alone
(`backend/app/agents/hypothesis_validator.py`). It weighs the model's candidates **and** structural rivals (dependency
origins, what the leaders depend on), records supporting / contradicting evidence and missing evidence for each, runs a bounded number
of **read-only tests** (`health_probe`, `error_logs_probe`: plain GETs of URLs from the system definition), re-scores and
re-ranks. A first guess that is demoted is shown as such. If the evidence does not separate the hypotheses the result is
**inconclusive** and the Safety Agent refuses an automatic action (`diagnosis_conclusive`). Scores are explicit heuristic
weights, **not probabilities** (the UI says so). The evidence-id check is unchanged: every cited id must have been
collected (or produced by a test) in that run.

### 3. Risk-aware recovery and human approval

`backend/app/agents/risk.py` classifies every proposed action as `low / medium / high / unacceptable` from facts only:
action type, the service's `criticality` and kind, its blast radius (how many services depend on it), an inconclusive or rule-based
diagnosis, earlier failed attempts, policy violations. **The model's own opinion of risk is never read.** `safety.risk.auto_approve_up_to`
(YAML, default `high` = the behaviour before this feature) decides which levels run automatically; riskier ones wait for a
human in the dashboard (*Recovery approvals*) for `approval_timeout_s`, after which the request expires and nothing runs.
`unacceptable` is rejected. Exactly-once: an approval can be used once (`consume`), and an action can be claimed once per
incident round (`recovery_ledger`). The orchestrator's final decision carries a *risk before / risk after* report.
Decisions are recorded (who, when, note). Approving needs the local machine or `FAULTPROOF_APPROVER_TOKEN`.
All actions still go through the recovery executor; the dashboard has no Docker access.

*Design decision:* the wait for a human is a node of the existing LangGraph graph that polls the database, not a LangGraph
`interrupt`: the graph runs in-process without a durable checkpointer, so an `interrupt` could not survive a restart any
better, and requests left pending by a restart are cancelled explicitly at startup.

### 4. Distributed tracing

The commerce services export OpenTelemetry spans (OTLP/HTTP) to **Jaeger** (`fp-jaeger`, UI on `127.0.0.1:16686`); the
`traceparent` header carries one checkout through gateway → order → inventory → Redis. Logs carry the `trace_id`. The Diagnosis
Agent reads recent traces (read-only, optional: if Jaeger is down or empty it says so and continues on logs and metrics) and cites them
as evidence (`trace:<id>`). The dashboard shows a waterfall per trace (also per incident, with the traces that crossed an
affected service), error spans in red, and a link to Jaeger. **A trace shows which call failed first and when, not why**: the
UI, the model instructions and the hypothesis scoring treat it as an observation of weak weight, never as proof of cause.

### 5. Incident memory (dashboard tab *Memory*)

Every analysis writes one record: a signature (affected services, error kinds, failing links: no raw logs), the first
diagnosis, the confirmed root cause (only after a verified recovery), what was tried and whether it worked, was rejected or
failed, and whether the first diagnosis was wrong. Retrieval is weighted Jaccard similarity in SQLite
(`backend/app/memory/`; `MemoryIndex` is the seam for a vector index later). Diagnosis gets similar incidents as evidence labelled
*PRIOR (not proof)*; Planning marks options that failed before in a similar incident and puts them behind alternatives. A past
success is **never** an approval: the action goes through Safety (and the risk gate) again. Secrets and personal data are
redacted before anything is stored. Incident details show similar incidents with what matches and what differs.

### 6. Benchmark and ablation study

`scripts/run_ablation.py` compares five systems on the same scenarios: rule-based baseline, graph-based RCA, multi-agent
without memory, with hypothesis verification, and the full system, with k/n, 95% intervals, mean and median times, LLM
calls/latency/estimated cost, unfinished-run rate and failed calls, in separate sections for mock and real LLM. The report states for each
step whether the data supports a difference. Phase 5 results are never touched. See [`experiments/README.md`](experiments/README.md).
**No real-LLM ablation has been run yet**, so the dashboard shows no ablation numbers until one is.

### 7. AI failure resilience

`backend/app/llm/gemini.py` tells 429 (per minute), the **daily quota**, 503/5xx, timeouts, connection errors and a refused
key apart, retries the transient ones with backoff (the server's hint wins, capped), keeps below `LLM_MAX_RPM` and, once the daily quota is
gone, sends **no further request** until it is due to reset. Every message is scrubbed of the API key. `MeteredProvider` counts requests,
latency, failures by kind and estimated tokens/cost (`LLM_PRICE_IN_PER_1M` / `LLM_PRICE_OUT_PER_1M`; without prices no cost is claimed), reuses the
validated answer to an identical question for a few minutes, and drives the header badge: **AI Available / Degraded Mode /
Quota Exhausted / Unavailable**, and **Mock LLM** (never shown as a live model). If the model is unreachable and
`analysis.deterministic_fallback` is on, Diagnosis falls back to a rule-based, read-only ranking from the dependency graph and
the evidence, labelled as such and counted as riskier; **Planning has no fallback**: no model, no plan, no automatic action.
A recovery is still only "successful" after Verification passed.

### 8. Multi-fault intelligence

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

### What was verified how

| Feature | Unit tests (fakes, no Docker/LLM) | Real Docker run (mock LLM, no quota) | Real Gemini |
|---|---|---|---|
| Chaos Lab | ✅ outcomes, cleanup, conflicts, auth/origin | ✅ Redis down, inventory errors/latency, double fault, Toxiproxy network latency, via the dashboard API | not run |
| Hypothesis testing | ✅ re-ranking, tests, inconclusive | ✅ ≥2 hypotheses and read-only tests on every real incident | not run |
| Risk and approval | ✅ levels, approve/reject/expire, exactly-once | auto path only (default policy); **the approval wait was not exercised on Docker** | not run |
| Tracing | ✅ Jaeger JSON, evidence, API | ✅ real traces gateway → order → inventory → Redis, used as evidence | n/a |
| Incident memory | ✅ | ✅ a second incident found the first as *PRIOR* evidence | not run |
| Ablation | ✅ plan, graph RCA, reports | **not run**: no ablation results exist yet | not run |
| AI resilience | ✅ every error kind, quota, status, fallback | mock status only | **not run**: the quota was exhausted earlier; the Gemini error paths are tested with fake HTTP responses only |
| Multi-fault intelligence | ✅ separation, plan, per-step safety/approval, partial/full states, migration, re-analysis, concurrency | ✅ two faults separated and both repaired (Redis + order errors, two crashes, a second fault appearing 40 s later: `FULLY_RECOVERED`, `agents_recovered=true`) | not run |

Honest limits seen in the real runs: a network fault on the order → inventory link was detected but attributed to `order`
(the ranking is a heuristic, not an oracle) and a restart cannot repair it (*recovery failed*, then the lab removed the toxic);
in the double fault the first Redis restart was verified but the order fault remained, and the next round was stopped by Safety
(inconclusive diagnosis). The reports say so instead of rounding it up.

---

## Tech stack

| Area | Technology |
|---|---|
| Agents & backend | Python 3.11, FastAPI, LangGraph, Pydantic |
| LLM | Provider-independent layer: Google Gemini (`gemini-3.6-flash`) and a deterministic mock for tests |
| Dependency analysis | NetworkX |
| Recovery | Python Docker SDK (recovery executor only) |
| Observability | Prometheus, structured logs with evidence ids, OpenTelemetry (OTLP) + Jaeger traces |
| Storage | SQLite (plain SQL, no ORM) |
| Dashboard | React, TypeScript, Vite, Tailwind CSS, React Flow, Recharts |
| Demo system | Docker Compose: gateway, order, inventory (FastAPI) and Redis; optional Toxiproxy overlay for network faults |
| Tests | Pytest (unit tests with mocked HTTP, LLM and Docker) + end-to-end scripts |

---

## Repository layout

```
backend/            FastAPI API and the agents (app/agents), LLM layer (app/llm), tools, schemas, SQLite
frontend/           Dashboard: topology, incident timeline, performance charts, experiment results
recovery-executor/  The only component allowed to act on Docker (allow-listed, audited)
demo-apps/          The system we break on purpose (commerce: gateway -> order -> inventory -> redis)
observability/      Prometheus configuration
systems/            System definitions: services, dependencies, thresholds, safety policies
experiments/        Fault scenarios (phase 5), lab scenarios, ablation, notes and reports
scripts/            Smoke test, traffic generator, completion tests, experiment runner and report
```

---

## Quick start (Windows / PowerShell)

**Prerequisites:** Python 3.11, Node.js LTS, Docker Desktop (running).

```powershell
# 1. Demo system + Prometheus
docker compose up -d --build

# 2. Backend (first time only: create the environment and install)
cd backend
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt -r ..\recovery-executor\requirements.txt
cd ..

# 3. Settings: copy .env.example to .env
#    LLM_PROVIDER=mock works without any API key; for Gemini set
#    LLM_PROVIDER=gemini, LLM_MODEL=gemini-3.6-flash and LLM_API_KEY (never commit .env)
copy .env.example .env
```

Run (each in its own terminal):

```powershell
# Backend API + agents (http://127.0.0.1:8000/docs)
cd backend
.\.venv\Scripts\python.exe -m uvicorn app.main:app --port 8000
```

```powershell
# Dashboard (http://localhost:5173)
cd frontend
npm install
npm run dev
```

```powershell
# Optional: recovery executor, so the agents may act (otherwise they only analyse)
cd recovery-executor
..\backend\.venv\Scripts\python.exe -m uvicorn executor.main:app --host 127.0.0.1 --port 8200
# then set FAULTPROOF_EXECUTOR_URL=http://127.0.0.1:8200 in .env and restart the backend
```

**Break something and watch:**

```powershell
backend\.venv\Scripts\python.exe scripts\traffic.py      # real order traffic (Ctrl+C to stop)
docker stop demo-redis                                     # in another terminal
```

Within about 20 seconds the dashboard shows the incident, the highlighted root cause and every agent decision.
With the executor running, Redis is restarted and the recovery is verified automatically; otherwise run
`docker start demo-redis` yourself.

| Endpoint | URL |
|---|---|
| Dashboard | http://localhost:5173 |
| FaultProof API (OpenAPI) | http://127.0.0.1:8000/docs |
| Demo checkout (verification transaction) | http://127.0.0.1:8100/checkout-test |
| Notification demo (verification transaction) | http://127.0.0.1:8300/notify-test |
| Prometheus | http://127.0.0.1:9090 |

**Second demo system (notification processing).** `docker compose up -d --build` also starts a different system:
`notify-api` (8300) → `notify-queue` (its own Redis) ← `notify-worker` (8301), described only by
[`systems/notification.yaml`](systems/notification.yaml). The same agents monitor and repair it with no code change;
the backend loads every file in `systems/`, and the dashboard switches systems with a selector. Try
`docker stop notify-worker` while traffic flows, or run the full check (mock LLM, no API key):

```powershell
backend\.venv\Scripts\python.exe scripts\notification_completion_test.py --provider mock
```

With the real model (`--provider gemini`), all three faults on this system the agents had never seen before
(worker stopped, queue stopped, worker error injection) were diagnosed correctly, repaired through the executor and
verified with a real notification, in 60-82 s from the fault.

---

## API

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/health` | API liveness |
| GET | `/api/systems`, `/api/systems/{id}` | System definitions |
| GET | `/api/systems/{id}/status` | Live health of every service + the real transaction (status and latency) |
| GET | `/api/systems/{id}/metrics/history` | Error rate and p95 latency per service (from Prometheus) |
| GET | `/api/incidents`, `/api/incidents/{id}` | Incidents with their shared `IncidentState` |
| GET | `/api/experiments/summary` | Phase 5 results (k/n and 95% intervals) from the committed `experiments/reports/phase5_summary.json` |
| GET | `/api/experiments/report` | The full Markdown experiment report |
| GET | `/api/incidents/{id}/decisions` | Every agent decision: input summary, output, status, time |
| GET | `/api/incidents/{id}/traces`, `/api/systems/{id}/traces` | Jaeger traces around an incident / recent (read-only) |
| GET | `/api/incidents/{id}/similar`, `/api/memory`, `/api/memory/{id}` | Incident memory: similar past incidents with what matches and differs |
| GET | `/api/llm/status` | `available / degraded / quota_exhausted / unavailable / mock`, counters, last (scrubbed) error |
| GET | `/api/approvals`, `/api/approvals/{id}` | Recovery approval requests |
| POST | `/api/approvals/{id}/approve`, `/reject` | Decide a pending request. **Local machine or `X-Approver-Token` only** |
| GET | `/api/chaos/status`, `/api/chaos/scenarios`, `/api/chaos/experiments[/{id}]`, `.../export?format=json\|csv` | Chaos Lab (read) |
| POST | `/api/chaos/experiments`, `/api/chaos/experiments/{id}/stop` | Start / stop an allow-listed experiment. **Needs `FAULTPROOF_CHAOS_LAB=1`, local machine or `X-Lab-Token`, no foreign `Origin`** |
| GET | `/api/experiments/ablation[/{name}]` | Generated ablation studies |

Everything is read-only except the two guarded groups above (Chaos Lab, approvals); only the agents (through the recovery executor) change the system otherwise.

---

## Tests

```powershell
# Unit tests (no Docker, no API key)
backend\.venv\Scripts\python.exe -m pytest backend/tests

# End-to-end checks against the running demo system
backend\.venv\Scripts\python.exe scripts\smoke_test.py
backend\.venv\Scripts\python.exe scripts\phase4_completion_test.py --provider mock   # success, blocked, failed, retry

# REAL integration of the advanced features: really stops Redis / injects faults through the Chaos Lab API (mock LLM, no quota)
backend\.venv\Scripts\python.exe scripts\chaos_lab_integration_test.py --scenarios redis_down,inventory_error_injection
# (network scenarios: docker compose -f compose.yaml -f compose.chaos.yaml up -d first)
```

The unit tests never touch Docker or the network: Docker, Jaeger, Toxiproxy, Gemini and the recovery executor are fakes there.

---

## Project status

| Phase | Scope | State |
|---|---|---|
| 1 | Infrastructure: demo microservices, Docker Compose, Prometheus, API, dashboard skeleton | ✅ |
| 2 | Monitoring Agent, incidents, SQLite history | ✅ |
| 3 | LangGraph Orchestrator, Diagnosis and Planning (Gemini), dependency analysis | ✅ |
| 4 | Safety, Recovery, Verification, recovery executor | ✅ |
| 5 | Fault experiments and baseline comparison | ✅ |
| 6 | Dashboard (topology, incident timeline, charts, experiment results page) | ✅ |
| 7 | Chaos Lab, hypothesis testing, risk-aware recovery with human approval, tracing, incident memory, ablation infrastructure, AI failure resilience, multi-fault intelligence | ✅ code and tests; see *What was verified how* |
| 5b | Second demo system (notification API + queue + worker), run by the unchanged agents with only `systems/notification.yaml` | ✅ (3 of 3 faults diagnosed, repaired and verified with Gemini and with the mock LLM) |

---

## License

MIT

## Counterfactual Recovery Simulator

Before the real system is touched, the Orchestrator tries the candidate recovery plans in isolated, throw-away copies of the demo system (`compose.sim.yaml`, one `fpsim-*` compose
project per plan: own network, generated container names, no volumes, loopback ports, resource limits). The observed fault is re-created from what can be *read* from the real system
(stopped container, fault-configuration endpoint), each plan is applied, judged by the Verification Agent with real test transactions, measured (error rate, p95, recovery time, side effects)
and removed again. Plans are ranked with reasons; only a plan that recovered the sandbox completely goes on to the normal Safety review, risk assessment and human approval, which still run
for real. If nothing could be simulated, the report says so and the unchanged pipeline continues (`simulation.on_unsupported`). Configure per system in `systems/*.yaml` (`simulation:`);
details and test results: `docs/COUNTERFACTUAL_RECOVERY_REPORT.md`; real-Docker check: `backend\.venv\Scripts\python.exe scripts\simulation_docker_test.py`.


## Adversarial Agent Security Lab

Logs, traces, remembered incidents and model output are treated as untrusted data: free text is neutralised structurally (known-shape fields only, instruction-like text withheld), evidence carries
its trust level and incident, the model's citations are checked against what was really collected, contradicting evidence makes a diagnosis INCONCLUSIVE, and a deterministic `ActionGate`
(allow-listed tools with Pydantic parameters, a Safety ticket, a matching human approval, one use only) stands between every agent and the recovery executor. The **Security Lab** tab runs 13
synthetic attack scenarios (TEST MODE, in-memory, no Docker/network/real LLM) and records every decision; download the report there or via `/api/security/report`.
Details and results: `docs/ADVERSARIAL_SECURITY_REPORT.md`.


## Intelligent recovery strategy selection

The Planning Agent's options become *strategies* (`backend/app/agents/strategy.py`): each is checked against hard policies first (allow-lists, protected services, root-cause candidates, unacceptable risk,
busy targets, overlapping steps, an action that already failed on an unchanged diagnosis, a failed simulation), the survivors get a transparent, configurable comparison score
(`systems/*.yaml: strategy:`; not a probability of success), simulation measurements and incident memory feed into it (capped), and the best one goes on to the unchanged Safety Agent / human approval /
ActionGate. After a failed verification the next round picks a different safe alternative or stops with NEEDS_ATTENTION. The incident page shows the comparison ("Recovery strategy comparison");
`GET /api/incidents/{id}/strategies`. Details: `docs/INTELLIGENT_RECOVERY_STRATEGY_REPORT.md`.

## Async failure intelligence and advanced root-cause reasoning

Systems with an `async:` section (`systems/*.yaml`) are observed through queue depth, oldest pending job, worker heartbeat, last success, throughput and failure/retry counts; a running container is not "healthy" if no job completes. Recovery is verified with real synthetic jobs. Details: `docs/ASYNC_FAILURE_INTELLIGENCE_REPORT.md`.

Diagnosis separates **root cause, independent failure, cascading failure, symptom, correlated event and unknown** (`backend/app/rca/`): the dependency graph and the evidence decide, the order in time only supports or contradicts. Evidence is scored per independent source (five records of one log are one source), the model's confidence is never treated as a probability, and thin evidence ends as INCONCLUSIVE. The first diagnosis, the corrected one and the reason are kept per round; recovery outcomes feed the next diagnosis as feedback (a failed action questions a hypothesis, a success does not prove it). The overall recovery state of an incident is reconciled in one place (`state_reconcile.py`). The incident page shows it all ("Root cause analysis"); `GET /api/incidents/{id}/rca`. Details: `docs/ADVANCED_ROOT_CAUSE_REASONING_REPORT.md`.

## Predictive failure detection (early warnings)

Systems with a `predictive:` section (`systems/*.yaml`) are watched through the **history** of their metrics (Prometheus range queries, timestamps kept): error rate, p95 latency, throughput, SLO error-budget burn, memory/CPU when exported, and for queue + worker systems queue depth, backlog growth, heartbeat age, job duration, retries and completion rate. Only metrics a system really exports are used; missing, stale, gappy or too short series are reported as *insufficient data*, never as normal or abnormal. The methods are light and explainable (robust baseline, EWMA, Theil-Sen slope, rank correlation, threshold proximity, a linear forecast with stated limits); nothing is trained.

**A warning is not an incident.** It has its own statuses (`PREDICTIVE_WARNING`, `CONFIRMED_ANOMALY`, `ACTUAL_INCIDENT`, `RESOLVED_WARNING`, `EXPIRED`, `UNKNOWN`) and table; it needs a confirmation window, is deduplicated, cooled down and closed with hysteresis; and it never starts a recovery. Only read-only things happen (an extra health re-check, a bounded faster evaluation, suggestions for a person). If a real incident follows, the warning is linked to it and the normal Diagnosis → Planning → Safety → Approval → Recovery → Verification chain applies. Dashboard tab *Predictive*; `GET /api/systems/{id}/predictive`. Details: `docs/PREDICTIVE_FAILURE_DETECTION_REPORT.md`.
