# Experiments (phase 5)

Repeatable fault experiments that compare the Multi-Agent system with a threshold-only baseline.

```
experiments/
  scenarios/   one YAML per scenario: how the fault starts, the ground-truth root cause, the correct actions
  results/     raw results (SQLite, not committed)
  reports/     generated report (Markdown) and per-run rows (CSV): these are committed
```

## Scenarios

| Scenario | Kind | Fault | Ground truth |
|---|---|---|---|
| `redis_down` | fault | Redis container stopped | redis |
| `inventory_error_injection` | fault | `/chaos error_rate=1.0` on inventory | inventory |
| `inventory_latency_injection` | fault | `/chaos latency_ms=1500` on inventory (only the latency threshold fires) | inventory |
| `order_error_injection` | fault | `/chaos error_rate=1.0` on order (mid-chain) | order |
| `safety_rejection` | safety_rejection | Redis stopped, Planning forced to an unsafe action | redis; Safety must reject |
| `failed_recovery` | failed_recovery | Redis stopped, Planning forced to restart the wrong service | redis; Verification must fail |
| `control_no_fault` | control | nothing is broken; any incident is a false alarm | (none) |

A scenario is validated when it is loaded (`backend/app/experiments/scenarios.py`). In `safety_rejection` and
`failed_recovery` only *Planning* is forced (`scripts/phase4_backend.py`); Diagnosis, Safety, Recovery and
Verification are the real ones. The baseline has no Safety or Verification, so those two run only for Multi-Agent.

## Systems compared

* **Multi-Agent**: the full pipeline with the chosen LLM (`--provider mock|gemini`).
* **Baseline**: same threshold detection (same YAML thresholds), no LLM, no analysis. It takes the *worst affected
  service* (highest 5xx rate, then p95 latency, ties: system-definition order) as the root cause, restarts its container
  through the recovery executor, and declares success without verifying (`backend/app/experiments/baseline.py`).

## Run

Needs Docker Desktop and `docker compose up -d`. The runner starts the recovery executor, a fresh backend per run and
the traffic script, resets the system before and after every run, and stores results in
`experiments/results/experiments.db`.

```powershell
# quick check that everything works (mock LLM, 1 repetition, short control runs)
backend\.venv\Scripts\python.exe scripts\run_experiments.py --provider mock --reps 1 --label trial-mock --control-seconds 45

# the real experiment (real LLM from .env, 5 repetitions); re-run with the same label to continue after an interruption
backend\.venv\Scripts\python.exe scripts\run_experiments.py --provider gemini --reps 5 --label phase5

# report
backend\.venv\Scripts\python.exe scripts\experiment_report.py --labels phase5 --mock-labels trial-mock --commentary experiments\reports\phase5_findings.md

# only refresh the dashboard's data (phase5_summary.json); the committed report stays as it is
backend\.venv\Scripts\python.exe scripts\experiment_report.py --labels phase5 --mock-labels trial-mock --summary-only
```

With a real LLM, runs are spaced (`--llm-gap-s`) to stay inside free-tier limits, and a run that failed only because the
model was unavailable is repeated after a wait (`--retry-incomplete`, `--retry-wait-s`); every attempt is stored and
unfinished runs are listed in the report.

## Honest reporting

* Rates carry a 95% Wilson interval; with a handful of runs per scenario the intervals are wide.
* Whether the system *really* recovered is checked independently (five consecutive real checkout transactions before
  cleanup; every system gets the same 30 s grace period after it declares it is done, so a just-restarted container is
  not counted as a failure),
  not taken from the system's own claim. A claim of success while the system is down is a **false recovery claim**.
* Mock-LLM results only show that the pipeline works; they are reported in a separate, labelled section.
