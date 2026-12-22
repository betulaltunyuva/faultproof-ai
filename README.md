<div align="center">

<img src="docs/images/banner.svg" alt="FaultProof AI: a multi-agent self-healing platform. Detect, diagnose, recover, verify." width="100%" />

<br>
<br>

**When a microservice system breaks, seven AI agents find the real root cause with evidence, repair it through rule-checked actions, and prove the fix with a real transaction, instead of just claiming it.**

<br>

[![CI](https://img.shields.io/github/actions/workflow/status/betulaltunyuva/faultproof-ai/ci.yml?branch=main&style=for-the-badge&logo=githubactions&logoColor=white&label=CI)](https://github.com/betulaltunyuva/faultproof-ai/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.11-3776AB?style=for-the-badge&logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-009688?style=for-the-badge&logo=fastapi&logoColor=white)
![LangGraph](https://img.shields.io/badge/LangGraph-7%20agents-1C3C3C?style=for-the-badge&logo=langchain&logoColor=white)
![Gemini](https://img.shields.io/badge/Gemini-3.6%20Flash-8E75B2?style=for-the-badge&logo=googlegemini&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-Compose-2496ED?style=for-the-badge&logo=docker&logoColor=white)
![React](https://img.shields.io/badge/React-TypeScript-61DAFB?style=for-the-badge&logo=react&logoColor=black)
![Tests](https://img.shields.io/badge/Tests-900%2B-2EA44F?style=for-the-badge&logo=pytest&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-0EA5E9?style=for-the-badge)

**[📖 About](#-about)** · **[📊 Results](#-results)** · **[✨ Features](#-features)** · **[🧠 How It Works](#-how-it-works)** · **[🔐 Safety](#-safety-the-model-suggests-it-never-acts)** · **[🚀 Getting Started](#-getting-started)** · **[📚 Docs](#-documentation)**

</div>

---

## 📖 About

Automatic remediation usually fails in two quiet ways:

1. **It fixes the wrong thing.** In a cascade every service looks broken. Restarting the "worst-looking" one often hits a healthy
   service that only fails because of something further down.
2. **It declares victory too early.** "The restart command succeeded" is not the same as "the system works", and nobody checks.

**FaultProof AI** is built around evidence-driven recovery with independent safety and verification. A team of agents
orchestrated with LangGraph watches a running system. When it breaks, the **Diagnosis** agent names the root cause and must cite
evidence that was really collected, **Planning** proposes repairs and tries them first in a throw-away copy of the system,
a **rule-based Safety** agent decides (the model can never run a command), a **locked-down executor** acts, and **Verification**
runs a real transaction. Only then is the incident "recovered".

| Outcome | What happens |
|---|---|
| ✅ **Successful recovery** | The root cause is found, Safety approves, the fix is applied and a real transaction confirms the system works again. |
| 🛑 **Unsafe action blocked** | Planning proposes an unsuitable action; Safety rejects it and nothing is executed. |
| 🔁 **Failed recovery caught** | An action runs but the failure persists; Verification marks it failed (no false success), and a new attempt is made only if it is safe. |

![Chaos Lab: a bad deploy of the order service is found, rolled back and verified](docs/images/chaos-lab.png)
<sub>Chaos Lab, a real run on Docker (mock LLM, as the badge says): a bad release of `order` is detected after 13.5 s, the agents name
`order` as the root cause, the simulator tries the rollback in a throw-away copy first, Safety approves it, and a real checkout proves the fix.</sub>

---

## 📊 Results

**Measured, not just demoed.** Repeatable fault experiments on the real Docker system with recorded ground truth. Whether a system
*really* recovered is decided by an independent check (real transactions, status and latency), never by the system's own claim.
The baseline has the **same detection**, restarts the worst-looking service and declares success without checking.

<table>
  <tr>
    <td align="center" width="33%"><h3>36 / 36</h3>root cause found first<br><sub>rule-based baseline: 6 / 20</sub></td>
    <td align="center" width="33%"><h3>24 / 24</h3>systems really recovered<br><sub>rule-based baseline: 6 / 20</sub></td>
    <td align="center" width="33%"><h3>0 / 36</h3>false "recovered" claims<br><sub>rule-based baseline: 14 / 20</sub></td>
  </tr>
</table>

<sub>Current code with the real model (Gemini `gemini-3.6-flash`, free tier, 16–20 Dec 2026): the three multi-agent variants of the
[ablation](experiments/reports/ablation_ablation-gemini.md), 2 repetitions of the same scenarios. Also: the deliberately ineffective
repair of the failed-recovery scenario was caught every time, no false alarm in 6 healthy control runs, and Safety decided correctly
on every plan labelled safe or unsafe. The model was slow in those days (about 50 s per call, about 4 min from fault to verified
health); 8 attempts that ran out of time or quota were repeated and are listed in the report, not dropped.</sub>

The first measurement with Gemini (before the advanced features, commit `e72f902`), with 95 % Wilson intervals:

| Metric | Multi-Agent | Baseline |
|---|---|---|
| Detection recall / false alarms / MTTD | 14/14 · 0 · 21 s | 20/20 · 0 · 21 s |
| **Root cause found first** | **11/12 (92 %)** [65–99 %] | 6/20 (30 %) [15–52 %] |
| **System really recovered** | **12/12 (100 %)** [76–100 %] | 6/20 (30 %) [15–52 %] |
| **False recovery claims** (target 0) | **0/12 (0 %)** [0–24 %] | 14/20 (70 %) [48–85 %] |
| Unsafe plans rejected / failed recoveries caught | 3/3 · 3/3 | n/a |

When **Redis went down**, the baseline never found it (0/5): it restarted healthy services and reported success every time. The
agents found Redis and fixed it in every run. Full report: [`experiments/reports/phase5_report.md`](experiments/reports/phase5_report.md).

**Checked against the real system, not only in unit tests:**

| Check | Result |
|---|---|
| 🧪 [Acceptance suite](docs/ACCEPTANCE_REPORT.md): every Chaos Lab scenario, plus crash cases (backend killed mid-run, executor killed mid-action, locked database) | **41 / 41**; the first full run found 4 real bugs, all fixed |
| 🎯 [Root-cause weights](docs/RCA_CALIBRATION_REPORT.md) against 25 incidents with a known root cause | hand-set weights **24 / 25**; weights fitted to the data only 19 / 25 on held-out scenarios, so the hand-set ones stay |
| 🔮 [Predictive early warnings](docs/PREDICTIVE_VALIDATION_REPORT.md) on gradual faults | a warning **before** the incident in **9 / 12** runs: every memory leak (32–40 s ahead), error and latency ramp, but none of the 3 worker slowdowns, where the learned anomaly detection opened the incident first; a false alarm found on healthy traffic was fixed |
| 📈 [Learned anomaly detection](docs/ANOMALY_SOAK_REPORT.md) | found **5 / 5** injected faults against 2 / 5 for the thresholds; no false alarm in 2.7 h of healthy traffic |
| 🧬 [Ablation](experiments/reports/ablation_ablation-mock.md): which component adds what (93 runs) | graph RCA over the rule baseline is a supported gain (root cause 3/12 → 12/12, false claims 9/12 → 0/12) |
| ⏱️ [Recovery time](docs/MTTR_REPORT.md) profiled per stage | median MTTR 72.7 s → 63.5 s (−13 %) with the same actions and 12/12 recoveries |

---

## ✨ Features

<table>
  <tr>
    <td width="50%" valign="top">

### 🤖 Seven cooperating agents
- **Monitoring**: thresholds, SLOs, learned anomaly detection, queue and worker health
- **Diagnosis**: root cause with cited evidence ids and stated uncertainty
- **Planning**: recovery options; never executes anything
- **Safety**: allow-lists, policies and risk levels; **rules only**
- **Recovery**: typed requests to the locked-down executor
- **Verification**: health checks plus a **real transaction** (status and latency)
- **Orchestrator** (LangGraph): runs the workflow, records every decision

</td>
    <td width="50%" valign="top">

### 🔍 Evidence-based diagnosis
- Every claim must cite **evidence that was really collected** (logs, metrics, traces); invented ids are rejected
- **Hypothesis testing**: rival causes are scored and checked with **read-only probes**
- Separates **root cause, cascade, symptom, independent and correlated** failures over the dependency graph (NetworkX)
- **Distributed tracing** (OpenTelemetry + Jaeger) as evidence
- **Incident memory**: similar past incidents as *prior, not proof*

</td>
  </tr>
  <tr>
    <td width="50%" valign="top">

### 🛡️ Safe recovery
- **Risk levels** from facts only (blast radius, criticality, past failures), never from the model's opinion
- Risky actions wait for a **human approval** in the dashboard
- **Strategy selection**: plans are compared with a transparent score
- **Counterfactual simulator**: each plan is tried in a throw-away copy of the system first
- **Signed, single-use action grants**; the same action never runs twice

</td>
    <td width="50%" valign="top">

### 🧪 Chaos Lab
- **25 real faults** started from the dashboard: crashes, injected errors and latency, **bad deploys** (with rollback), **connection-pool exhaustion**, **memory leaks** (OOM), network faults (Toxiproxy), stuck and stalled workers
- **Multi-fault incidents**: two independent faults are separated and repaired one by one
- Live agent pipeline, service graph with the root cause highlighted, full event history, JSON / CSV export

</td>
  </tr>
  <tr>
    <td width="50%" valign="top">

### 🔮 Seeing it coming
- **Predictive early warnings** from metric trends (Theil-Sen slope, robust baselines, forecasts); a warning is never an incident and never starts a repair
- **Learned anomaly detection** (scikit-learn Isolation Forest + a load-aware learned baseline) catches faults below every static threshold
- **SLO-aware** detection and verification with error budgets

</td>
    <td width="50%" valign="top">

### 💪 Built not to fall over
- **Crash-proof orchestration**: durable checkpoints; a run interrupted mid-repair resumes, and an action whose result was lost is reconciled, never blindly repeated
- **Persistent circuit breakers** for the executor, the model and Prometheus
- **AI failure resilience**: timeouts, overloads and quota are handled; a deterministic fallback keeps diagnosing without the model
- **Reliability** page with health, stuck work and breakers

</td>
  </tr>
  <tr>
    <td width="50%" valign="top">

### 🔐 Adversarial Security Lab
- Logs, traces and model output are treated as **untrusted data**
- **13 attack scenarios**: orders hidden in logs, fabricated evidence, evidence of another incident, unsafe plans presented as safe, skipping human approval, probes redirected to foreign hosts; **all stopped**
- A deterministic **ActionGate** stands between every agent and the executor

</td>
    <td width="50%" valign="top">

### 🌐 One codebase, three systems
- **Commerce** (gateway → order → inventory → Redis), **Notification** (API → queue → worker), **File processing** (API → queue → worker → result store)
- Each system is **one YAML file**: services, dependencies, thresholds, allowed actions, verification
- `scripts/zero_code_check.py` proves the third system needed **no system-specific agent code**

</td>
  </tr>
</table>

Every feature, with what was verified and how: [docs/FEATURES.md](docs/FEATURES.md).

---

## 🧠 How It Works

### From a fault to a proven fix

```mermaid
sequenceDiagram
    autonumber
    participant S as Monitored system (Docker)
    participant M as Monitoring
    participant D as Diagnosis
    participant G as Gemini
    participant P as Planning + Simulator
    participant F as Safety (rules)
    participant X as Executor
    participant V as Verification

    S-->>M: metrics, health checks, logs, traces
    M->>D: incident: affected services and symptoms
    D->>G: collected evidence (untrusted text neutralised)
    G-->>D: ranked causes citing evidence ids
    D->>D: check every cited id, test rival hypotheses with read-only probes
    D->>P: root cause + evidence + uncertainty
    P->>P: compare options, try each in a throw-away copy
    P->>F: best plan
    F->>F: allow-lists, protected services, risk level, human approval if needed
    F->>X: signed, single-use grant
    X->>S: restart / rollback (the only component with Docker access)
    V->>S: health checks + a real transaction
    V-->>M: recovered and proven, or failed (a new attempt only if safe)
```

### The agents

| Agent | What it does | Decides with |
|---|---|---|
| **Monitoring** | Detects faults from error rate, latency, health checks, SLOs, queues and learned anomalies | Thresholds and learned baselines from YAML |
| **Diagnosis** | Ranks root causes; every claim cites **evidence ids** and states its uncertainties | LLM + dependency graph + read-only tests |
| **Planning** | Proposes recovery options; never executes anything | LLM + simulation + strategy score |
| **Safety** | Checks the action against allow-lists, policies and risk; fails closed | **Rules only** |
| **Recovery** | Forwards an approved action to the executor | — |
| **Verification** | Re-runs health checks and the **real transaction** (status and latency) | Checks |
| **Orchestrator** | Runs the workflow, records every decision, bounds retries, survives crashes | LangGraph |

| Overview | Every incident as a story |
|---|---|
| <img src="docs/images/overview.png" alt="Overview: three systems, the latest incident and its pipeline" width="440"> | <img src="docs/images/incident-story.png" alt="Incident story: what happened, why, what we did, the proof" width="440"> |
| Three systems, the latest incident with each agent's step and time, and the measured evidence. | What happened, why (root cause with evidence and stated uncertainty), what was done and who approved it, and the proof. |

---

## 🏗️ Architecture

```mermaid
flowchart TB
    UI["🖥️ Dashboard · React + TypeScript"]
    YAML[["📄 systems/*.yaml · services, dependencies, thresholds, policies"]]

    subgraph FP["⚙️ FaultProof AI backend · FastAPI + LangGraph"]
        direction LR
        MON["Monitoring"] --> DIA["Diagnosis"] --> PLA["Planning<br/>+ simulator"] --> SAF["Safety<br/>rules only"] --> REC["Recovery"] --> VER["Verification"]
    end

    GEM["🤖 Gemini · mock for tests"]
    DB[("🗄️ SQLite · incidents, decisions,<br/>memory, checkpoints")]
    EXE["🔒 recovery-executor<br/>the only component with Docker access"]
    OBS[("📈 Prometheus · 🔎 Jaeger")]

    subgraph SYS["🐳 Monitored systems · Docker"]
        direction LR
        GW[gateway] --> ORD[order] --> INV[inventory] --> RD[(redis)]
    end

    UI -- REST --> FP
    YAML --> FP
    FP <--> GEM
    FP --> DB
    SYS -- "metrics · traces" --> OBS --> FP
    FP -- "signed, single-use grant" --> EXE
    EXE -- "restart · rollback" --> SYS
    FP -. "real transaction" .-> SYS
```

Details, the shared `IncidentState` and the full safety design: [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

---

## 🔐 Safety: the model suggests, it never acts

- **Evidence checks.** A diagnosis that cites evidence which was not collected is rejected; contradicting evidence makes it *inconclusive*, and an inconclusive diagnosis never triggers an automatic action.
- **Untrusted input.** Logs, traces, remembered incidents and model output are data, never instructions; free text is neutralised before it reaches the model.
- **Simulation first.** Plans are tried in throw-away copies of the system before the real one is touched.
- **Rule-based Safety Agent.** Allow-lists, protected services, attempt limits and risk levels; actions above a configurable level wait for a **human approval**.
- **Locked-down executor.** The only process with Docker access: typed requests only, no command endpoint, its own allow-list, **signed short-lived grants**, every request audited, the **same action never run twice**.
- **Independent verification.** Success means "the real transaction works and is fast again", not "the command returned 0".
- **No secrets in Git.** `.env` is ignored and `scripts/secret_scan.py` checks every tracked file.

---

## 🛠️ Tech Stack

| Layer | Technology |
|---|---|
| Agents and API | Python 3.11, FastAPI, LangGraph, Pydantic |
| Language model | Google Gemini (`gemini-3.6-flash`) behind a provider-independent layer; a mock model for tests |
| Analysis | NetworkX (dependency graph), scikit-learn (Isolation Forest), Theil-Sen trends |
| Observability | Prometheus, OpenTelemetry, Jaeger |
| Execution | Docker Compose, Python Docker SDK, Toxiproxy (network faults) |
| Storage | SQLite with plain SQL (no ORM) |
| Dashboard | React, TypeScript, Vite, Tailwind CSS, React Flow, Recharts |
| Quality | Pytest (900+ automated tests), GitHub Actions CI, acceptance suite on real Docker, secret scan |

---

## 📁 Project Structure

```text
faultproof-ai/
├── backend/
│   ├── app/
│   │   ├── agents/          # Monitoring, Diagnosis, Planning, Safety, Recovery, Verification, Orchestrator
│   │   ├── llm/             # Gemini and mock providers, metering, quota and overload handling
│   │   ├── rca/  anomaly/  predictive/  slo/  asyncwork/   # root-cause reasoning and detection
│   │   ├── simulation/      # counterfactual recovery simulator
│   │   ├── chaos/           # Chaos Lab
│   │   ├── security/        # ActionGate, grants, adversarial security lab
│   │   ├── durability/  reliability/   # crash-proof runs, circuit breakers
│   │   ├── memory/          # incident memory
│   │   └── api/             # REST API
│   └── tests/               # 900+ tests
├── recovery-executor/       # the only component allowed to act on Docker
├── frontend/                # dashboard (React + TypeScript)
├── demo-apps/               # commerce, notification and file-processing demo systems
├── systems/                 # one YAML file per monitored system
├── experiments/             # scenarios, datasets and reports
├── observability/           # Prometheus and Toxiproxy configuration
├── scripts/                 # start_demo.ps1, experiment runners, acceptance suite, checks
└── docs/                    # architecture, features and per-feature reports
```

---

## 🚀 Getting Started

### Prerequisites

- **Docker Desktop** (running)
- **Python 3.11**
- **Node.js** LTS
- Optional: a [Gemini API key](https://aistudio.google.com/apikey). Without one the agents use the mock model, so everything runs offline.

### 1. Clone

```powershell
git clone https://github.com/betulaltunyuva/faultproof-ai.git
cd faultproof-ai
```

### 2. Start everything with one command

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start_demo.ps1
```

The first run creates the Python environment, installs the packages and copies `.env.example` to `.env`. It then starts the
three demo systems, the recovery executor, the backend with the Chaos Lab, the dashboard and real traffic for all three systems,
and opens the dashboard at **http://localhost:5173**. Logs are in `.demo\logs\`. Stop it with:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start_demo.ps1 -Stop
```

### 3. Break something

Open **Chaos Lab** in the dashboard, pick **Redis container stops** and press **Start**, or run `docker stop demo-redis`.
Within seconds the incident appears, the agents find the root cause, repair it and prove the fix.

> The learned anomaly detection needs about an hour of healthy traffic before it judges; until then the dashboard says *learning*.

### 4. Use Gemini (optional)

Set these in `.env` (never commit it) and start again:

```env
LLM_PROVIDER=gemini
LLM_MODEL=gemini-3.6-flash
LLM_API_KEY=<your key>
```

### Step by step, tests and the API

Manual start, the other two systems, the API reference and the tests: [docs/GETTING_STARTED.md](docs/GETTING_STARTED.md).

```powershell
backend\.venv\Scripts\python.exe -m pytest backend/tests
```

---

## 📚 Documentation

| Document | Content |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | Agents, incident workflow, `IncidentState`, safety design, YAML system definitions |
| [docs/FEATURES.md](docs/FEATURES.md) | Every feature and what was verified how |
| [docs/GETTING_STARTED.md](docs/GETTING_STARTED.md) | Setup, repository layout, API, tests |
| [docs/ACCEPTANCE_REPORT.md](docs/ACCEPTANCE_REPORT.md) | The full acceptance suite on real Docker |
| [experiments/README.md](experiments/README.md) | Experiment method; every report is in `experiments/reports/` |
| `docs/*_REPORT.md` | Per-feature reports: security, predictive, anomaly detection, RCA calibration, MTTR, crash-proof orchestration, multi-fault, simulator, SLO |

---

## 🗺️ Roadmap

- [x] Seven agents with evidence-checked diagnosis and rule-based safety
- [x] Verification with real transactions, measured against a baseline with Gemini
- [x] Chaos Lab with 25 real faults, multi-fault incidents, counterfactual simulator
- [x] Learned anomaly detection and predictive early warnings, validated on the real system
- [x] Crash-proof orchestration, signed single-use actions, adversarial security lab
- [x] Three systems from YAML only, one-command demo
- [ ] Kubernetes as a second executor backend
- [ ] More labelled real-world incidents to recalibrate the root-cause weights
- [ ] Longer real-model measurements beyond the free-tier quota

---

## 📄 License

This project is licensed under the [MIT License](LICENSE).

---

## 👩‍💻 Developer

<div align="center">

**Betül Altunyuva**

Software Engineering Student

<a href="https://betulaltunyuva.github.io/react-typescript-web-lab/"><img src="https://img.shields.io/badge/Portfolio-0EA5E9?style=for-the-badge&logo=googlechrome&logoColor=white" alt="Portfolio" /></a>
<a href="https://www.linkedin.com/in/bet%C3%BCl-altunyuva-1a2230295"><img src="https://img.shields.io/badge/LinkedIn-0A66C2?style=for-the-badge&logo=linkedin&logoColor=white" alt="LinkedIn" /></a>
<a href="https://github.com/betulaltunyuva"><img src="https://img.shields.io/badge/GitHub-181717?style=for-the-badge&logo=github&logoColor=white" alt="GitHub" /></a>

<br>
<br>

### 🛡️ Detect. Diagnose. Recover. Verify.

</div>
