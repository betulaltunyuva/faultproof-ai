# Feature 6 – SLO-Aware Self-Healing

Status: implemented; 27 new tests (mock Prometheus / fake HTTP). A short real-Docker check on the third demo system is in
`ZERO_CODE_TRANSFER_REPORT.md` (healthy → `FULLY_RECOVERED`; injected 1.2 s latency → not recovered). No real-Gemini run.

## Idea
"Up and answering 200" is not "healthy". Each system now states what *good enough* means (`slo:` in `systems/*.yaml`) and the
agents use it in three places: detect (Monitoring), reason (Diagnosis, Planning, Strategy) and judge (Verification).

## Configuration (`slo:` per system, per-service override, validated at load)
`targets` (availability, error rate derived from it, `p95_latency_s`, `min_requests`), `services:` overrides, `evaluation_window`,
`budget_window`, `breach_confirm` (consecutive breaching checks before an alarm), `stabilization_s`, `verify_interval_s`,
`verify_min_requests`, `detect` / `verify` switches. Without an `slo:` section nothing changes (tested).

## What is computed (`backend/app/slo/`)
| Piece | What |
|---|---|
| `evaluator.py` | From Prometheus windows: requests, errors, p50/p95/p99 → availability, error rate, breach list, **error budget consumed** (own, longer window) and **burn rate**; per-service state `ok / breach / no_traffic / insufficient_data`; **cause**: `own` or `dependency` (+ `inherited_from`) by walking the dependency graph |
| `store.py` | `slo_samples`, `slo_breaches`; breach **confirmation streak**, breach duration, `transient` count (a short blip never opens an incident) |
| `verify.py` | After the normal health loop passes: real probes over a **stabilization window** with at least `verify_min_requests` samples |
| `api/slo.py` | `GET /api/systems/{id}/slo`, `/slo/history`, `/api/incidents/{id}/slo` |

No traffic / too few requests is **never a verdict** (neither success nor alarm); overall `no_data`.

## Agent integration
* **Monitoring** – confirmed SLO breaches become findings (a service can be *up* and still open an incident).
* **Diagnosis** – `metric:<svc>:slo` evidence, trust `measured`, incl. "probably inherited from X" for dependency-caused breaches.
* **Planning** – receives `slo_breaches`; instruction to repair the cause, not the inheriting service.
* **Strategy** – `slo` score part (weight configurable, default 8), active only when SLO evidence exists (tested both ways).
* **Verification** – `FULLY_RECOVERED / PARTIALLY_RECOVERED / SLO_DEGRADED / FAILED / INCONCLUSIVE`:
  INCONCLUSIVE = too few samples; FAILED = error rate ≥ 50 %; SLO_DEGRADED = error rate or latency over target; PARTIALLY = another service unhealthy/in breach or the stabilization window incomplete.
* **Orchestrator / multi-fault** – `retry_gate` maps the state to outcomes `slo_degraded / partially_recovered / inconclusive` and retries; `aggregate_recovery` can return `SLO_DEGRADED`.
* **Dashboard** – `Slo.tsx` (health, availability, error rate, p95, budget, breach timeline – Recharts), `SloRecovery.tsx` (before/after in the incident, stabilization status).

## Tests (`backend/tests/test_slo.py`, 27)
healthy · high error rate · high latency only · dependency-caused · transient blip · long breach · post-recovery ok · post-recovery breach ·
insufficient data · zero traffic · Prometheus unreadable · multi-fault aggregation · strategy regression · no-`slo:` regression ·
config validation · API endpoints · shipped YAMLs stay valid.

## Decisions
* SLO `detect` and `verify` are **on** for commerce and notification (a deliberate behaviour change; one YAML line turns them off).
* Verification state `SLO_DEGRADED` etc. keeps incident `verification_status = failed` (not recovered) – honest, no new vocabulary in old screens.
* **Bug found and fixed during regression:** the Counterfactual Simulator's sandbox verification also ran the 10 s SLO stabilization window and timed out its plan budget (5 simulation tests failed in the full run). The sandbox is a throw-away copy without traffic history, so `VerificationAgent(check_slo=False)` is now passed there. Simulation tests green again.

## Limits
* Percentiles need histogram buckets; with coarse buckets p95 is an upper bound.
* Error budget is per process-visible window (`budget_window`), not a calendar month.
* Dependency attribution is structural (graph), not causal proof; Diagnosis still weighs it with other evidence.
* Not run with real Gemini; the real-Docker evidence is one short check (see Zero-Code report).
