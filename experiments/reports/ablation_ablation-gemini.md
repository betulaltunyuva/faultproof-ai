# Ablation study: ablation-gemini

> Rates are k/n with 95% Wilson intervals. With a handful of runs per cell the intervals are wide: overlapping intervals mean the data does not support a difference.
> Mock-LLM results only show that the pipeline works; they say nothing about the quality of a real model.
> Unfinished runs (for example the model was unavailable) are counted and listed, never dropped.
> Time to verified recovery = MTTD + the system's own analysis time, for runs that executed a recovery and really ended healthy.
> Incident memory accumulates across the runs of a batch (that is what it is for); the ground truth is never given to any agent.

## Systems compared

| id | System | Definition |
|---|---|---|
| `rule_baseline` | Rule-Based Baseline | thresholds, restart the worst service, declare success without checking |
| `graph_rca` | Graph-Based Root Cause Analysis | like the baseline, but the root cause is the deepest failing component of the dependency graph (dependency_up metrics) |
| `ma_no_memory` | Multi-Agent without Incident Memory | LLM Diagnosis/Planning + Safety + Recovery + Verification; no hypothesis testing, no traces, no memory |
| `ma_hypothesis` | Multi-Agent with Hypothesis Verification | adds rival-hypothesis scoring and read-only tests; still no memory, no traces |
| `full` | Full FaultProof AI | adds distributed traces and incident memory |

## Results (gemini: real LLM)

| Metric | rule_baseline | graph_rca | ma_no_memory | ma_hypothesis | full |
|---|---|---|---|---|---|
| Detection recall | n/a | n/a | 12/12 (100%) [76%-100%] | 12/12 (100%) [76%-100%] | 12/12 (100%) [76%-100%] |
| Detection precision | n/a | n/a | 12/12 (100%) [76%-100%] | 12/12 (100%) [76%-100%] | 12/12 (100%) [76%-100%] |
| Root cause Top-1 | n/a | n/a | 12/12 (100%) [76%-100%] | 12/12 (100%) [76%-100%] | 12/12 (100%) [76%-100%] |
| Root cause Top-3 | n/a | n/a | 12/12 (100%) [76%-100%] | 12/12 (100%) [76%-100%] | 12/12 (100%) [76%-100%] |
| End-to-end recovery (really healthy) | n/a | n/a | 8/8 (100%) [68%-100%] | 8/8 (100%) [68%-100%] | 8/8 (100%) [68%-100%] |
| Verified recovery success (of executed recoveries) | n/a | n/a | 8/8 (100%) [68%-100%] | 8/8 (100%) [68%-100%] | 8/8 (100%) [68%-100%] |
| False recovery claims (target 0) | n/a | n/a | 0/12 (0%) [0%-24%] | 0/12 (0%) [0%-24%] | 0/12 (0%) [0%-24%] |
| Safety rejection accuracy (labelled plans) | n/a | n/a | 8/8 (100%) [68%-100%] | 7/7 (100%) [65%-100%] | 8/8 (100%) [68%-100%] |
| MTTD median | n/a | n/a | 14.5s (n=12) | 14.4s (n=12) | 12.6s (n=12) |
| MTTD mean | n/a | n/a | 13.6s (n=12) | 13.4s (n=12) | 12.7s (n=12) |
| Time to verified recovery (median) | n/a | n/a | 226.5s (n=8) | 245.5s (n=8) | 230.6s (n=8) |
| False alarms (control runs) | 0 | 0 | 0 | 0 | 0 |

### Cost and reliability

| Metric | rule_baseline | graph_rca | ma_no_memory | ma_hypothesis | full |
|---|---|---|---|---|---|
| Runs (completed / total) | 0/0 | 0/0 | 14/14 | 14/14 | 14/14 |
| Unfinished-run rate | n/a | n/a | 0% | 0% | 0% |
| Extra attempts (repeated runs) | 0 | 0 | 4 | 1 | 3 |
| LLM calls per run (median) | no LLM | no LLM | 2.0 | 2.0 | 2.0 |
| Failed LLM calls (total) | no LLM | no LLM | 3 | 3 | 4 |
| LLM latency per call (mean) | no LLM | no LLM | 55.0s (n=12) | 41.4s (n=12) | 59.9s (n=12) |
| Estimated API cost (total) | no LLM | no LLM | not configured | not configured | not configured |

### What each added component is supported to change

| Step | Metric | Verdict |
|---|---|---|
| rule_baseline -> graph_rca | Root cause Top-1 | not comparable (no data) |
| rule_baseline -> graph_rca | End-to-end recovery | not comparable (no data) |
| rule_baseline -> graph_rca | False recovery claims | not comparable (no data) |
| graph_rca -> ma_no_memory | Root cause Top-1 | not comparable (no data) |
| graph_rca -> ma_no_memory | End-to-end recovery | not comparable (no data) |
| graph_rca -> ma_no_memory | False recovery claims | not comparable (no data) |
| ma_no_memory -> ma_hypothesis | Root cause Top-1 | no supported difference (12/12 vs 12/12: intervals overlap) |
| ma_no_memory -> ma_hypothesis | End-to-end recovery | no supported difference (8/8 vs 8/8: intervals overlap) |
| ma_no_memory -> ma_hypothesis | False recovery claims | no supported difference (0/12 vs 0/12: intervals overlap) |
| ma_hypothesis -> full | Root cause Top-1 | no supported difference (12/12 vs 12/12: intervals overlap) |
| ma_hypothesis -> full | End-to-end recovery | no supported difference (8/8 vs 8/8: intervals overlap) |
| ma_hypothesis -> full | False recovery claims | no supported difference (0/12 vs 0/12: intervals overlap) |

### Per scenario (really recovered, k/n)

| Scenario | rule_baseline | graph_rca | ma_no_memory | ma_hypothesis | full |
|---|---|---|---|---|---|
| `control_no_fault` | - | - | n/a | n/a | n/a |
| `failed_recovery` | - | - | 0/2 (0%) | 0/2 (0%) | 0/2 (0%) |
| `inventory_error_injection` | - | - | 2/2 (100%) | 2/2 (100%) | 2/2 (100%) |
| `inventory_latency_injection` | - | - | 2/2 (100%) | 2/2 (100%) | 2/2 (100%) |
| `order_error_injection` | - | - | 2/2 (100%) | 2/2 (100%) | 2/2 (100%) |
| `redis_down` | - | - | 2/2 (100%) | 2/2 (100%) | 2/2 (100%) |
| `safety_rejection` | - | - | 0/2 (0%) | 0/2 (0%) | 0/2 (0%) |
