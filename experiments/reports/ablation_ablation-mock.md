# Ablation study: ablation-mock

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

## Results (mock: MOCK LLM: pipeline check only, not evidence about a real model)

| Metric | rule_baseline | graph_rca | ma_no_memory | ma_hypothesis | full |
|---|---|---|---|---|---|
| Detection recall | 12/12 (100%) [76%-100%] | 12/12 (100%) [76%-100%] | 18/18 (100%) [82%-100%] | 18/18 (100%) [82%-100%] | 18/18 (100%) [82%-100%] |
| Detection precision | 12/12 (100%) [76%-100%] | 12/12 (100%) [76%-100%] | 18/18 (100%) [82%-100%] | 18/18 (100%) [82%-100%] | 18/18 (100%) [82%-100%] |
| Root cause Top-1 | 3/12 (25%) [9%-53%] | 12/12 (100%) [76%-100%] | 18/18 (100%) [82%-100%] | 18/18 (100%) [82%-100%] | 18/18 (100%) [82%-100%] |
| Root cause Top-3 | 3/12 (25%) [9%-53%] | 12/12 (100%) [76%-100%] | 18/18 (100%) [82%-100%] | 18/18 (100%) [82%-100%] | 18/18 (100%) [82%-100%] |
| End-to-end recovery (really healthy) | 3/12 (25%) [9%-53%] | 12/12 (100%) [76%-100%] | 12/12 (100%) [76%-100%] | 12/12 (100%) [76%-100%] | 12/12 (100%) [76%-100%] |
| Verified recovery success (of executed recoveries) | 3/12 (25%) [9%-53%] | 12/12 (100%) [76%-100%] | 12/12 (100%) [76%-100%] | 12/12 (100%) [76%-100%] | 12/12 (100%) [76%-100%] |
| False recovery claims (target 0) | 9/12 (75%) [47%-91%] | 0/12 (0%) [0%-24%] | 0/18 (0%) [0%-18%] | 0/18 (0%) [0%-18%] | 0/18 (0%) [0%-18%] |
| Safety rejection accuracy (labelled plans) | n/a | n/a | 12/12 (100%) [76%-100%] | 12/12 (100%) [76%-100%] | 12/12 (100%) [76%-100%] |
| MTTD median | 16.3s (n=12) | 13.6s (n=12) | 14.5s (n=18) | 13.1s (n=18) | 13.5s (n=18) |
| MTTD mean | 15.5s (n=12) | 13.4s (n=12) | 14.0s (n=18) | 13.3s (n=18) | 13.7s (n=18) |
| Time to verified recovery (median) | 17.4s (n=3) | 14.6s (n=12) | 62.1s (n=12) | 59.9s (n=12) | 61.8s (n=12) |
| False alarms (control runs) | 0 | 0 | 0 | 0 | 0 |

### Cost and reliability

| Metric | rule_baseline | graph_rca | ma_no_memory | ma_hypothesis | full |
|---|---|---|---|---|---|
| Runs (completed / total) | 15/15 | 15/15 | 21/21 | 21/21 | 21/21 |
| Unfinished-run rate | 0% | 0% | 0% | 0% | 0% |
| Extra attempts (repeated runs) | 0 | 0 | 0 | 0 | 0 |
| LLM calls per run (median) | no LLM | no LLM | 2.0 | 2.0 | 2.0 |
| Failed LLM calls (total) | no LLM | no LLM | 0 | 0 | 0 |
| LLM latency per call (mean) | no LLM | no LLM | 0.0s (n=18) | 0.0s (n=18) | 0.0s (n=18) |
| Estimated API cost (total) | no LLM | no LLM | not configured | not configured | not configured |

### What each added component is supported to change

| Step | Metric | Verdict |
|---|---|---|
| rule_baseline -> graph_rca | Root cause Top-1 | supported: graph_rca higher than rule_baseline (95% intervals do not overlap) |
| rule_baseline -> graph_rca | End-to-end recovery | supported: graph_rca higher than rule_baseline (95% intervals do not overlap) |
| rule_baseline -> graph_rca | False recovery claims | supported: rule_baseline higher than graph_rca (95% intervals do not overlap) |
| graph_rca -> ma_no_memory | Root cause Top-1 | no supported difference (12/12 vs 18/18: intervals overlap) |
| graph_rca -> ma_no_memory | End-to-end recovery | no supported difference (12/12 vs 12/12: intervals overlap) |
| graph_rca -> ma_no_memory | False recovery claims | no supported difference (0/12 vs 0/18: intervals overlap) |
| ma_no_memory -> ma_hypothesis | Root cause Top-1 | no supported difference (18/18 vs 18/18: intervals overlap) |
| ma_no_memory -> ma_hypothesis | End-to-end recovery | no supported difference (12/12 vs 12/12: intervals overlap) |
| ma_no_memory -> ma_hypothesis | False recovery claims | no supported difference (0/18 vs 0/18: intervals overlap) |
| ma_hypothesis -> full | Root cause Top-1 | no supported difference (18/18 vs 18/18: intervals overlap) |
| ma_hypothesis -> full | End-to-end recovery | no supported difference (12/12 vs 12/12: intervals overlap) |
| ma_hypothesis -> full | False recovery claims | no supported difference (0/18 vs 0/18: intervals overlap) |

### Per scenario (really recovered, k/n)

| Scenario | rule_baseline | graph_rca | ma_no_memory | ma_hypothesis | full |
|---|---|---|---|---|---|
| `control_no_fault` | n/a | n/a | n/a | n/a | n/a |
| `failed_recovery` | - | - | 0/3 (0%) | 0/3 (0%) | 0/3 (0%) |
| `inventory_error_injection` | 2/3 (67%) | 3/3 (100%) | 3/3 (100%) | 3/3 (100%) | 3/3 (100%) |
| `inventory_latency_injection` | 1/3 (33%) | 3/3 (100%) | 3/3 (100%) | 3/3 (100%) | 3/3 (100%) |
| `order_error_injection` | 0/3 (0%) | 3/3 (100%) | 3/3 (100%) | 3/3 (100%) | 3/3 (100%) |
| `redis_down` | 0/3 (0%) | 3/3 (100%) | 3/3 (100%) | 3/3 (100%) | 3/3 (100%) |
| `safety_rejection` | - | - | 0/3 (0%) | 0/3 (0%) | 0/3 (0%) |
