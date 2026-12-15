# Getting started, API and tests

Back to the [README](../README.md).

## Repository layout

```
backend/            FastAPI API and the agents (app/agents), LLM layer (app/llm), tools, schemas, SQLite
frontend/           Dashboard: topology, incident timeline, performance charts, experiment results
recovery-executor/  The only component allowed to act on Docker (allow-listed, audited)
demo-apps/          The systems we break on purpose: commerce, notification, fileproc (file processing)
observability/      Prometheus, Toxiproxy (network faults) configuration
systems/            System definitions: services, dependencies, thresholds, safety policies
experiments/        Fault scenarios (phase 5), lab scenarios, ablation, notes and reports
scripts/            Smoke test, traffic generator, completion tests, experiment runner and report
docs/               Architecture, features, this guide and per-feature reports
```

## Quick start (Windows / PowerShell)

**Prerequisites:** Python 3.11, Node.js LTS, Docker Desktop (running).

**Everything with one command:** `powershell -ExecutionPolicy Bypass -File scripts\start_demo.ps1` does all of the steps
below (the first run creates `backend\.venv`, installs the Python and dashboard packages and copies `.env.example` to `.env`),
starts the executor and the backend with `FAULTPROOF_EXECUTOR_URL` and `FAULTPROOF_CHAOS_LAB=1` (and the Toxiproxy URL when it
is up), the dashboard, and traffic for all three systems, then opens http://localhost:5173. Options: `-NoBuild` (do not
rebuild the images), `-NoTraffic`, `-NoBrowser`; `-Stop` stops what it started (the Docker containers keep running).
Logs: `.demo\logs\`.

Step by step:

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
[`systems/notification.yaml`](../systems/notification.yaml). The same agents monitor and repair it with no code change;
the backend loads every file in `systems/`, and the dashboard switches systems with a selector. Try
`docker stop notify-worker` while traffic flows, or run the full check (mock LLM, no API key):

```powershell
backend\.venv\Scripts\python.exe scripts\notification_completion_test.py --provider mock
```

With the real model (`--provider gemini`), all three faults on this system the agents had never seen before
(worker stopped, queue stopped, worker error injection) were diagnosed correctly, repaired through the executor and
verified with a real notification, in 60-82 s from the fault (run on 2026-12-02, before the advanced features).

**Third demo system (file processing).** Start it together with the main stack so the same Prometheus scrapes it:

```powershell
docker compose -f compose.yaml -f compose.fileproc.yaml up -d --build
backend\.venv\Scripts\python.exe scripts\fileproc_real_test.py   # real Docker run, mock LLM
```

It is described only by [`systems/file_processing.yaml`](../systems/file_processing.yaml); `scripts\zero_code_check.py verify` lists every core change since it was added (all declared, general-purpose).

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
| GET | `/api/systems/{id}/anomaly` | Learned anomaly detection: models, training samples, latest verdict per service (read-only) |
| GET | `/api/incidents/{id}/timeline` | Time per stage of one incident (Monitoring confirmation, Diagnosis, ..., Verification) and the longest stage (read-only) |

The table lists the main endpoints; the advanced features add more (see [FEATURES.md](FEATURES.md)). Every endpoint that changes
state is guarded: Chaos Lab and Security Lab runs (`FAULTPROOF_CHAOS_LAB=1`, local machine or `X-Lab-Token`), approvals,
run reconciliation and simulation cancel (local machine or `X-Approver-Token`), and every POST refuses a foreign `Origin`.
Only the agents, through the recovery executor, change the monitored systems.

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

# Learned anomaly detection vs. thresholds: record ~45 min on the real commerce system (backend stopped), or replay the committed dataset
backend\.venv\Scripts\python.exe scripts\anomaly_benchmark.py run
backend\.venv\Scripts\python.exe scripts\anomaly_benchmark.py evaluate experiments\datasets\anomaly_<time>.json
# Long false-alarm check: record healthy traffic with a changing load (default 2 h, backend stopped), then replay it as the live monitor
# runs; several recordings can be combined. A cut-off recording can be finished from its progress file -> docs\ANOMALY_SOAK_REPORT.md
backend\.venv\Scripts\python.exe scripts\anomaly_soak.py record --hours 2
backend\.venv\Scripts\python.exe scripts\anomaly_soak.py finish experiments\datasets\anomaly_soak_<time>.partial.json
backend\.venv\Scripts\python.exe scripts\anomaly_soak.py evaluate experiments\datasets\anomaly_soak_<time>.json [more recordings ...]
# Self-healing of a fault below the thresholds, end to end (thresholds only vs. learned detector deciding; ~20 min, backend stopped)
backend\.venv\Scripts\python.exe scripts\anomaly_e2e.py run

# MTTR per stage on the real commerce system (mock LLM, ~30 min; backend stopped), and a before/after comparison -> docs\MTTR_REPORT.md
backend\.venv\Scripts\python.exe scripts\mttr_profile.py run --label after
backend\.venv\Scripts\python.exe scripts\mttr_profile.py compare before after --notes experiments\reports\mttr_changes.md
```

The unit tests never touch Docker or the network: Docker, Jaeger, Toxiproxy, Gemini and the recovery executor are fakes there.

### Acceptance suite (one command, real Docker)

`scripts/acceptance.py` runs every end-to-end check against all three demo systems with the real recovery executor and the mock
LLM (no API key, no quota) and writes [ACCEPTANCE_REPORT.md](ACCEPTANCE_REPORT.md) (+ `experiments/reports/acceptance_report.json`).
Exit code 1 when any case did not behave as expected.

```powershell
docker compose -f compose.yaml -f compose.chaos.yaml -f compose.fileproc.yaml up -d --build
backend\.venv\Scripts\python.exe scripts\acceptance.py --list     # what would run
backend\.venv\Scripts\python.exe scripts\acceptance.py --quick    # one case per group, about 15-20 minutes
backend\.venv\Scripts\python.exe scripts\acceptance.py            # everything, about 2 hours
backend\.venv\Scripts\python.exe scripts\acceptance.py --suite resilience
backend\.venv\Scripts\python.exe scripts\acceptance.py --resume           # continue an interrupted run where it stopped
backend\.venv\Scripts\python.exe scripts\acceptance.py --cases bad_deploy_order --no-report  # single cases, report untouched
```

Groups: **commerce** (every Chaos Lab scenario, including the realistic faults), **fileproc** (6 scenarios; a scripted operator
approves the high-risk steps, as a person would), **resilience** (backend killed while the executor acts, executor killed mid-action and
reconciled by the scripted operator, executor down, backend database locked, Prometheus down, a whole system stopped, no-fault
control), **approval** (a request that expires; approve one step and reject the next),
**safety** (phase 4: forbidden plan refused, a recovery that does not help is reported as failed, retry limit), **notification**.

### Continuous integration

`.github/workflows/ci.yml` runs on every push and pull request: backend and executor tests, the three demo apps' tests, dashboard
type check / lint / build, the zero-code check and a secret scan (`scripts/secret_scan.py`). `.github/workflows/acceptance.yml`
runs the acceptance suite on a Linux runner with Docker; it is started by hand (Actions → Acceptance → Run workflow).

## Development phases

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
| 8 | Third demo system (file processing), counterfactual simulator, strategy selection, crash-proof orchestration, SLO-aware verification, predictive warnings, async and root-cause reasoning, cross-system learning, security lab | ✅ code and tests; Docker runs with the mock LLM; not yet with Gemini (see [FEATURES.md](FEATURES.md)) |
