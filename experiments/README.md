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

## Ablation study (which component adds what)

`scripts/run_ablation.py` runs the **same scenarios** against five systems and stores the results in their own database
(`experiments/results/ablation.db`) and report files (`experiments/reports/ablation_<label>.md/.json/_runs.csv`). The
phase 5 results are never touched or mixed in (a test checks the phase 5 files byte for byte).

| id | System | What it is |
|---|---|---|
| `rule_baseline` | Rule-Based Baseline | thresholds, restart the worst service, declare success without checking |
| `graph_rca` | Graph-Based Root Cause Analysis | same, but the root cause comes from the dependency graph and `dependency_up` metrics (no LLM) |
| `ma_no_memory` | Multi-Agent without Incident Memory | the agent pipeline with hypothesis testing, traces and memory switched OFF |
| `ma_hypothesis` | Multi-Agent with Hypothesis Verification | adds rival-hypothesis scoring and read-only tests |
| `full` | Full FaultProof AI | adds distributed traces and incident memory |

```powershell
# what would run (touches nothing)
backend\.venv\Scripts\python.exe scripts\run_ablation.py --dry-run --reps 3

# pipeline check with the mock LLM (no quota; says nothing about a real model)
backend\.venv\Scripts\python.exe scripts\run_ablation.py --provider mock --reps 1 --label ablation-mock --control-seconds 45

# the real study (uses the Gemini quota; resumable with the same label)
backend\.venv\Scripts\python.exe scripts\run_ablation.py --provider gemini --reps 3 --label ablation-gemini

# rebuild the reports from the stored results
backend\.venv\Scripts\python.exe scripts\ablation_report.py --labels ablation-gemini
```

Measured per system: detection precision/recall, root cause Top-1/Top-3, MTTD (mean and median), time to verified recovery,
verified recovery success, false recovery claims, safety rejection accuracy, LLM calls, LLM latency, estimated API cost
(only if `LLM_PRICE_IN_PER_1M` / `LLM_PRICE_OUT_PER_1M` are set) and the share of runs that could not finish. Every rate is
printed as k/n with a 95% Wilson interval, and the report states for each step whether the data **supports** a difference
(non-overlapping intervals) or not. Mock and real-LLM results are in separate sections; repeated attempts and unfinished
runs are counted and listed, not dropped. Incident memory accumulates across the runs of one batch (that is its purpose);
the ground truth is never given to an agent (a test checks that no agent/tool code reads scenarios).

The dashboard's *Experiments* tab shows a finished study under the phase 5 results; until one has been run it says so.

## Root-cause weight calibration

`scripts/rca_calibration.py collect` runs every commerce and file-processing Chaos Lab scenario on real Docker (mock LLM) and records
the inputs of the hypothesis validator's final ranking, labelled with the true root cause, in `datasets/rca_calibration/`
(`--resume` continues an interrupted collection). `evaluate` replays the ranking offline with any weights and writes
`docs/RCA_CALIBRATION_REPORT.md` (accuracy, +-50 % sensitivity, one weight at a time, learned weights by leave-one-scenario-out
cross-validation). The weights in the code are changed only by a person, after reading the report.

## Predictive early-warning validation

`scripts/predictive_validation.py collect` runs gradual faults (latency, error-rate and worker-slowdown ramps; the memory-leak Chaos Lab
scenario), transient spikes and healthy traffic with a load step on the real stacks and records every early warning and incident
(`datasets/predictive_validation/`; `--resume` continues, `--soak-rep` / `--label` add a further healthy run after a change).
`evaluate` writes `docs/PREDICTIVE_VALIDATION_REPORT.md`: whether a warning came before the incident and how much earlier, and the
false alarms of transients and healthy traffic.
