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
| Detection recall | 4/4 (100%) [51%-100%] | 4/4 (100%) [51%-100%] | 6/6 (100%) [61%-100%] | 6/6 (100%) [61%-100%] | 6/6 (100%) [61%-100%] |
| Detection precision | 4/4 (100%) [51%-100%] | 4/4 (100%) [51%-100%] | 6/6 (100%) [61%-100%] | 6/6 (100%) [61%-100%] | 6/6 (100%) [61%-100%] |
| Root cause Top-1 | 0/4 (0%) [0%-49%] | 4/4 (100%) [51%-100%] | 6/6 (100%) [61%-100%] | 6/6 (100%) [61%-100%] | 6/6 (100%) [61%-100%] |
| Root cause Top-3 | 0/4 (0%) [0%-49%] | 4/4 (100%) [51%-100%] | 6/6 (100%) [61%-100%] | 6/6 (100%) [61%-100%] | 6/6 (100%) [61%-100%] |
| End-to-end recovery (really healthy) | 0/4 (0%) [0%-49%] | 4/4 (100%) [51%-100%] | 4/4 (100%) [51%-100%] | 4/4 (100%) [51%-100%] | 4/4 (100%) [51%-100%] |
| Verified recovery success (of executed recoveries) | 0/4 (0%) [0%-49%] | 4/4 (100%) [51%-100%] | 4/4 (100%) [51%-100%] | 4/4 (100%) [51%-100%] | 4/4 (100%) [51%-100%] |
| False recovery claims (target 0) | 4/4 (100%) [51%-100%] | 0/4 (0%) [0%-49%] | 0/6 (0%) [0%-39%] | 0/6 (0%) [0%-39%] | 0/6 (0%) [0%-39%] |
| Safety rejection accuracy (labelled plans) | n/a | n/a | 4/4 (100%) [51%-100%] | 4/4 (100%) [51%-100%] | 4/4 (100%) [51%-100%] |
| MTTD median | 16.0s (n=4) | 12.5s (n=4) | 13.7s (n=6) | 13.1s (n=6) | 12.9s (n=6) |
| MTTD mean | 16.0s (n=4) | 12.8s (n=4) | 13.6s (n=6) | 13.0s (n=6) | 13.0s (n=6) |
| Time to verified recovery (median) | n/a | 13.8s (n=4) | 58.0s (n=4) | 56.0s (n=4) | 56.0s (n=4) |
| False alarms (control runs) | 0 | 0 | 0 | 0 | 0 |

### Cost and reliability

| Metric | rule_baseline | graph_rca | ma_no_memory | ma_hypothesis | full |
|---|---|---|---|---|---|
| Runs (completed / total) | 5/5 | 5/5 | 7/7 | 7/7 | 7/7 |
| Unfinished-run rate | 0% | 0% | 0% | 0% | 0% |
| Extra attempts (repeated runs) | 0 | 0 | 0 | 0 | 0 |
| LLM calls per run (median) | no LLM | no LLM | 2.0 | 2.0 | 2.0 |
| Failed LLM calls (total) | no LLM | no LLM | 0 | 0 | 0 |
| LLM latency per call (mean) | no LLM | no LLM | 0.0s (n=6) | 0.0s (n=6) | 0.0s (n=6) |
| Estimated API cost (total) | no LLM | no LLM | not configured | not configured | not configured |

### What each added component is supported to change

| Step | Metric | Verdict |
|---|---|---|
| rule_baseline -> graph_rca | Root cause Top-1 | supported: graph_rca higher than rule_baseline (95% intervals do not overlap) |
| rule_baseline -> graph_rca | End-to-end recovery | supported: graph_rca higher than rule_baseline (95% intervals do not overlap) |
| rule_baseline -> graph_rca | False recovery claims | supported: rule_baseline higher than graph_rca (95% intervals do not overlap) |
| graph_rca -> ma_no_memory | Root cause Top-1 | no supported difference (4/4 vs 6/6: intervals overlap) |
| graph_rca -> ma_no_memory | End-to-end recovery | no supported difference (4/4 vs 4/4: intervals overlap) |
| graph_rca -> ma_no_memory | False recovery claims | no supported difference (0/4 vs 0/6: intervals overlap) |
| ma_no_memory -> ma_hypothesis | Root cause Top-1 | no supported difference (6/6 vs 6/6: intervals overlap) |
| ma_no_memory -> ma_hypothesis | End-to-end recovery | no supported difference (4/4 vs 4/4: intervals overlap) |
| ma_no_memory -> ma_hypothesis | False recovery claims | no supported difference (0/6 vs 0/6: intervals overlap) |
| ma_hypothesis -> full | Root cause Top-1 | no supported difference (6/6 vs 6/6: intervals overlap) |
| ma_hypothesis -> full | End-to-end recovery | no supported difference (4/4 vs 4/4: intervals overlap) |
| ma_hypothesis -> full | False recovery claims | no supported difference (0/6 vs 0/6: intervals overlap) |

### Per scenario (really recovered, k/n)

| Scenario | rule_baseline | graph_rca | ma_no_memory | ma_hypothesis | full |
|---|---|---|---|---|---|
| `control_no_fault` | n/a | n/a | n/a | n/a | n/a |
| `failed_recovery` | - | - | 0/1 (0%) | 0/1 (0%) | 0/1 (0%) |
| `inventory_error_injection` | 0/1 (0%) | 1/1 (100%) | 1/1 (100%) | 1/1 (100%) | 1/1 (100%) |
| `inventory_latency_injection` | 0/1 (0%) | 1/1 (100%) | 1/1 (100%) | 1/1 (100%) | 1/1 (100%) |
| `order_error_injection` | 0/1 (0%) | 1/1 (100%) | 1/1 (100%) | 1/1 (100%) | 1/1 (100%) |
| `redis_down` | 0/1 (0%) | 1/1 (100%) | 1/1 (100%) | 1/1 (100%) | 1/1 (100%) |
| `safety_rejection` | - | - | 0/1 (0%) | 0/1 (0%) | 0/1 (0%) |
