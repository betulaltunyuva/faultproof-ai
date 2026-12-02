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

## Tech stack

| Area | Technology |
|---|---|
| Agents & backend | Python 3.11, FastAPI, LangGraph, Pydantic |
| LLM | Provider-independent layer: Google Gemini (`gemini-3.6-flash`) and a deterministic mock for tests |
| Dependency analysis | NetworkX |
| Recovery | Python Docker SDK (recovery executor only) |
| Observability | Prometheus, structured logs with evidence ids |
| Storage | SQLite (plain SQL, no ORM) |
| Dashboard | React, TypeScript, Vite, Tailwind CSS, React Flow, Recharts |
| Demo system | Docker Compose: gateway, order, inventory (FastAPI) and Redis |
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
experiments/        Fault scenarios, experiment notes and reports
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

The API is read-only; only the agents (through the recovery executor) can change the system.

---

## Tests

```powershell
# Unit tests (no Docker, no API key)
backend\.venv\Scripts\python.exe -m pytest backend/tests

# End-to-end checks against the running demo system
backend\.venv\Scripts\python.exe scripts\smoke_test.py
backend\.venv\Scripts\python.exe scripts\phase4_completion_test.py --provider mock   # success, blocked, failed, retry
```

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
| 5b | Second demo system (notification API + queue + worker), run by the unchanged agents with only `systems/notification.yaml` | ✅ (3 of 3 faults diagnosed, repaired and verified with Gemini and with the mock LLM) |

---

## License

MIT
