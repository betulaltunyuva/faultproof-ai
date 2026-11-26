# FaultProof AI

**Multi-Agent Autonomous Failure Diagnosis & Verified Recovery Platform**

> Detect. Diagnose. Recover. Verify.

FaultProof AI watches a microservice system, and when something breaks, a team of
specialised agents finds the root cause, proposes a fix, has the fix checked by an
independent safety policy, applies it through a locked-down executor, and then
**verifies** that the system actually recovered — instead of just claiming it did.

## Status

| Phase | Scope | State |
|---|---|---|
| 0 | Repo skeleton, demo microservices, Docker Compose, Prometheus | ✅ |
| 1 | End-to-end agent pipeline (LangGraph, mock LLM), incident store, dashboard | ⏳ |
| 2 | Real LLM diagnosis/planning with evidence validation | ⏳ |
| 3 | Isolated recovery executor, safety policies, prompt-injection defence | ⏳ |
| 4 | Fault scenarios, benchmark harness, baseline comparison | ⏳ |
| 5 | Topology view, charts, second demo system (config only) | ⏳ |

## Repository layout

```
backend/            FastAPI API + multi-agent logic (Python 3.11)
frontend/           React + TypeScript dashboard (Vite)
recovery-executor/  The only component allowed to touch Docker (allow-listed actions)
demo-apps/          Systems we break on purpose (commerce: gateway → order → inventory → redis)
observability/      Prometheus configuration
systems/            Per-system YAML: services, dependencies, health checks, allowed actions
experiments/        Fault scenarios, datasets and benchmark results
scripts/            Dev and test automation
tests/              Cross-component / integration tests
```

## Quick start (Windows / PowerShell)

Prerequisites: Python 3.11, Node.js LTS, Docker Desktop (running).

```powershell
# 1. Demo system + Prometheus
docker compose up -d --build

# 2. Backend
cd backend
.\.venv\Scripts\Activate.ps1          # create first with: py -3.11 -m venv .venv
pip install -r requirements-dev.txt
uvicorn app.main:app --reload --port 8000

# 3. Frontend (new terminal)
cd frontend
npm install
npm run dev                           # http://localhost:5173

# 4. Smoke test (new terminal, from repo root)
backend\.venv\Scripts\python.exe scripts\smoke_test.py
```

| Endpoint | URL |
|---|---|
| Gateway (synthetic checkout) | http://127.0.0.1:8100/checkout-test |
| Order service | http://127.0.0.1:8101/health |
| Inventory service | http://127.0.0.1:8102/health |
| Prometheus | http://127.0.0.1:9090 |
| FaultProof API | http://127.0.0.1:8000/docs |
| Dashboard | http://localhost:5173 |

Every demo service exposes `/health`, `/metrics` (Prometheus), `/logs` (structured,
evidence-addressable log records) and `/chaos` (fault injection: error rate, latency).

## License

MIT
