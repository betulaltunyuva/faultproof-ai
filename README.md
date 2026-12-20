# FaultProof AI

[![CI](https://github.com/betulaltunyuva/faultproof-ai/actions/workflows/ci.yml/badge.svg)](https://github.com/betulaltunyuva/faultproof-ai/actions/workflows/ci.yml)

**Multi-Agent Autonomous Failure Diagnosis & Verified Recovery Platform**

> **Detect. Diagnose. Recover. Verify.**

When a microservice system breaks, FaultProof AI does not just restart something and hope. A team of AI agents
**finds the root cause with evidence**, **proposes** a fix, has it checked by **independent, rule-based safety
policies**, applies it through a **locked-down executor**, and then **proves with a real transaction** that the
system works again — instead of just claiming it does.

- **7 cooperating agents** orchestrated with LangGraph: the LLM *suggests*, rules *decide*, an executor *acts*,
  verification *proves*.
- **Measured, not just demoed:** on the same faults, the agents found the right root cause in **92%** of runs
  against **30%** for a threshold-only baseline, and made **0 false "recovered" claims** against **14 of 20**.
- **One agent codebase, three different systems** (e-commerce, notifications, file processing), each described only
  by a YAML file.
- **Safety in depth:** the model can never run a command; every action passes rule-based checks and an allow-listed
  executor.

![Chaos Lab: a bad deploy of the order service is found, rolled back and verified](docs/images/chaos-lab.png)
<sub>Chaos Lab, a real run on Docker (with the mock LLM, as the badge says): a bad release of `order` is detected after 13.5 s, the agents name `order` as the root
cause, the simulator tries the rollback in a throw-away copy first, Safety approves it, and a real checkout proves the fix.</sub>

---

## The problem

Automatic remediation usually fails in two quiet ways:

1. **It fixes the wrong thing.** In a cascade every service looks broken; restarting the "worst-looking" one often
   hits a healthy service that only fails because of something further down.
2. **It declares victory too early.** "The restart command succeeded" is not the same as "the system works".

FaultProof AI is built around **evidence-driven recovery with independent safety and verification**, and shows three
outcomes on a running system:

| Outcome | What happens |
|---|---|
| **Successful recovery** | The agents find the root cause, Safety approves, the fix is applied and Verification confirms the real transaction works again. |
| **Unsafe action blocked** | Planning proposes an unsuitable action; it is rejected and nothing is executed. |
| **Failed recovery caught** | An action runs but the failure persists; Verification marks it failed (no false success), and a new attempt is made only if it is safe. |

---

## Results

Repeatable fault experiments with recorded ground truth, against a baseline with the **same detection** that restarts
the worst-looking service and declares success without verification. Whether a system *really* recovered is decided by
an independent check (real transactions, status and latency, same grace period for both), never by the system's own
claim. Multi-Agent with Gemini (`gemini-3.6-flash`, 3 repetitions per scenario), baseline 5 repetitions;
`k/n (percent) [95% Wilson interval]`:

| Metric | Multi-Agent | Baseline |
|---|---|---|
| Detection recall / false alarms / MTTD | 14/14 · 0 · 21 s | 20/20 · 0 · 21 s |
| **Root cause found first (RCA top-1)** | **11/12 (92%) [65-99%]** | 6/20 (30%) [15-52%] |
| **System really recovered** | **12/12 (100%) [76-100%]** | 6/20 (30%) [15-52%] |
| **False recovery claims** (target 0) | **0/12 (0%) [0-24%]** | 14/20 (70%) [48-85%] |
| Unsafe plans rejected / failed recoveries caught | 3/3 · 3/3 | n/a |

- When **Redis went down**, the baseline never found it (0/5): it restarted healthy services and reported success
  every time. The agents found Redis and fixed it in every run.
- Detection is identical; the difference is **diagnosis, choice of action and verification**. The price is analysis
  time: median 45 s with the LLM vs. about 1.5 s for the baseline.
- The experiments caught a real gap in our own system (a slow checkout still answered `200` and was counted as fixed);
  Verification now also requires the transaction to be fast.

> These numbers were measured with the agents as of commit `72d4f69`, before the [advanced features](docs/FEATURES.md)
> were added. Full report with every run and its limits: [`experiments/reports/phase5_report.md`](experiments/reports/phase5_report.md).

**Re-measured with the current code and the real model** (Gemini `gemini-3.6-flash`, free tier, 2026-12-16 to 2026-12-20;
the three multi-agent variants of the [ablation](experiments/reports/ablation_ablation-gemini.md), 2 repetitions of the same
scenarios): the root cause was found first in **36/36** incidents, the system really recovered in every run of the four
ordinary fault scenarios (**24/24**), the deliberately ineffective repair of the failed-recovery scenario was caught every
time, **0/36** false "recovered" claims, no false alarm in 6 healthy control runs, and Safety decided correctly on every plan
labelled safe or unsafe. The model was slow in those days (about 50 s per call, so about 4 min from fault to verified health);
8 attempts that ran out of time or quota were repeated and are listed in the report, not dropped.

**Checked against the real system, not only in unit tests** (real Docker, Prometheus and executor; mock LLM):

| Check | Result |
|---|---|
| [Acceptance suite](docs/ACCEPTANCE_REPORT.md): every Chaos Lab scenario, crash and restart cases (backend killed mid-run, executor killed mid-action, locked database) | **41/41**; the first full run found 4 real bugs, all fixed |
| [Root-cause weights](docs/RCA_CALIBRATION_REPORT.md) against 25 incidents with known root cause | hand-set weights **24/25** top-1; weights fitted to the data **19/25** on held-out scenarios, so the hand-set ones stay |
| [Predictive early warnings](docs/PREDICTIVE_VALIDATION_REPORT.md) on gradual faults | a warning **before** the incident in **9/9** runs of memory leak, error and latency ramps (memory leak: 32-40 s ahead); a false alarm found on healthy traffic was fixed |

---

## How it works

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

| Agent | What it does | Decides with |
|---|---|---|
| **Monitoring** | Detects faults from error rate, latency and health checks | Thresholds from YAML |
| **Diagnosis** | Ranks root causes; every claim cites **evidence ids** (logs, metrics, traces) and states its uncertainties | LLM + dependency graph |
| **Planning** | Proposes recovery options; never executes anything | LLM |
| **Safety** | Checks the action against allow-lists and policies; fails closed | **Rules only** |
| **Recovery** | Forwards an approved action to the executor | — |
| **Verification** | Re-runs health checks and the **real transaction** (status and latency) | Checks |
| **Orchestrator** | Runs the workflow, records every decision, bounds retries | LangGraph |

```mermaid
flowchart LR
    F[Fault] --> M[Monitoring] --> D[Diagnosis] --> P[Planning] --> S{Safe?}
    S -- No --> STOP[Stop and report]
    S -- Yes --> R[Recovery] --> V{Really fixed?}
    V -- Yes --> OK[Record success and evidence]
    V -- No --> RETRY{New attempt safe?}
    RETRY -- Yes --> D
    RETRY -- No --> STOP
```

Details, the shared `IncidentState` and the full safety design: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

| Overview | Every incident as a story |
|---|---|
| <img src="docs/images/overview.png" alt="Overview: three systems, the latest incident and its pipeline" width="440"> | <img src="docs/images/incident-story.png" alt="Incident story: what happened, why, what we did, the proof" width="440"> |
| Three systems, the latest incident with each agent's step and time, and the measured evidence. | What happened, why (root cause with evidence and stated uncertainty), what was done and who approved it, and the proof. |

---

## Safety: the model suggests, it never acts

1. **Evidence checks:** a diagnosis that cites evidence which was not collected is rejected.
2. **Strategy selection and a counterfactual simulator:** plans are compared, and tried in a throw-away copy of the
   system before the real one is touched.
3. **Rule-based Safety Agent and risk levels:** allow-lists, protected services, attempt limits; actions above a
   configurable risk level wait for a **human approval** in the dashboard.
4. **Locked-down executor:** the only process with Docker access; typed requests only, no command endpoint, its own
   allow-list check, every request audited, the same action never run twice.
5. **Independent verification:** success means "the real transaction works and is fast again".

---

## One agent codebase, three systems

| System | Components | Checked |
|---|---|---|
| **Commerce** | gateway → order → inventory → Redis | Phase 5 experiments with Gemini; end-to-end tests on Docker |
| **Notification** | API → queue → worker | 3 of 3 faults diagnosed, repaired and verified with Gemini (before the advanced features) and with the mock LLM |
| **File processing** | API → queue → worker → result store | Worker crash and stuck worker recovered on Docker (mock LLM) |

Each system is described only in [`systems/*.yaml`](systems/) (services, dependencies, thresholds, allowed actions,
verification). `scripts/zero_code_check.py` proves that adding the third system needed no system-specific agent code.

---

## Beyond the core

Chaos Lab (start real faults from the dashboard) · hypothesis testing with read-only probes · risk-aware recovery with
human approval · distributed tracing (OpenTelemetry + Jaeger) · incident memory · multi-fault handling · counterfactual
recovery simulator · crash-proof orchestration · SLO-aware verification · predictive early warnings · adversarial
security lab · AI failure resilience (quota, timeouts, fallback) · realistic faults (bad deploy with `rollback_deployment`,
connection-pool exhaustion, memory leak with OOM; a deploy is modelled as an in-image version switch, so a restart does not undo it).
Learned anomaly detection (scikit-learn: per-service, load-aware learned baseline + Isolation Forest) decides next to the thresholds: on the real
system it found 5 of 5 injected faults against 2 of 5 for the thresholds, raised no false alarm in 2.7 h of healthy traffic with a changing load
([report](docs/ANOMALY_SOAK_REPORT.md)), and Verification confirms a repair of such a fault only when the detector judges the services normal again
([end to end](docs/ANOMALY_E2E_REPORT.md)). The ablation says honestly which part does the work.
Recovery time is profiled per stage (`GET /api/incidents/{id}/timeline`, shown in the dashboard's agent pipeline): simulating the candidate plans side by side and
a 5 s monitoring cadence cut the median MTTR from 72.7 s to 63.5 s (−13 %, up to −29 % when two plans are simulated) with the same actions and 12/12 recoveries ([report](docs/MTTR_REPORT.md)).
Each is described, with what was verified and how, in [docs/FEATURES.md](docs/FEATURES.md).

---

## Quick start (Windows / PowerShell)

Needs Python 3.11, Node.js LTS and Docker Desktop. `LLM_PROVIDER=mock` runs everything without an API key.

**One command** (first run installs everything; starts the three demo systems, the recovery executor, the backend with the
Chaos Lab, the dashboard and real traffic for all three systems, then opens the dashboard):

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start_demo.ps1
```

Stop it with `scripts\start_demo.ps1 -Stop`. Logs are in `.demo\logs\`. Or step by step:
No `py` launcher (or it does not find 3.11)? Use the full path of Python 3.11's `python.exe` instead of `py -3.11`.

```powershell
docker compose -f compose.yaml -f compose.chaos.yaml -f compose.fileproc.yaml up -d --build   # all three demo systems
py -3.11 -m venv backend\.venv
backend\.venv\Scripts\python.exe -m pip install -r backend\requirements-dev.txt -r recovery-executor\requirements.txt
copy .env.example .env
```

```powershell
cd backend; .\.venv\Scripts\python.exe -m uvicorn app.main:app --port 8000      # API + agents
```

```powershell
cd frontend; npm install; npm run dev                                           # dashboard: http://localhost:5173
```

Then break something: `docker stop demo-redis` and watch the dashboard. Recovery executor, Gemini, the other two
systems, the API and the tests: [docs/GETTING_STARTED.md](docs/GETTING_STARTED.md).

---

## Documentation

| | |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Agents, incident workflow, `IncidentState`, safety design, YAML system definitions |
| [docs/FEATURES.md](docs/FEATURES.md) | The advanced features and what was verified how |
| [docs/GETTING_STARTED.md](docs/GETTING_STARTED.md) | Setup, repository layout, API, tests |
| [experiments/README.md](experiments/README.md) | Experiment method; reports in `experiments/reports/` |
| `docs/*_REPORT.md` | Per-feature development and test reports |

---

## Tech stack

Python 3.11 · FastAPI · LangGraph · Pydantic · Google Gemini (provider-independent LLM layer, mock for tests) ·
NetworkX · scikit-learn (Isolation Forest) · Docker Compose + Python Docker SDK · Prometheus · OpenTelemetry + Jaeger · SQLite (plain SQL) ·
React · TypeScript · Vite · Tailwind CSS · React Flow · Recharts · Pytest (890+ automated tests).

---

## License

MIT
