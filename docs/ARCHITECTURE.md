# Architecture, agents and safety

Back to the [README](../README.md).

## The seven agents

| Agent | Role | How it decides |
|---|---|---|
| **Orchestrator** | Runs the incident workflow, passes each agent's output to the next, records every step by incident id, bounds retries. | LangGraph state machine |
| **Monitoring** | Reads error rate, p95 latency and health from Prometheus and health checks; opens an incident only after consecutive bad checks; resolves it after consecutive clean checks. Optionally also a learned detector (Isolation Forest + learned normal range per service, trained on the system's own healthy history; `monitoring.anomaly`). | Thresholds from YAML; learned models (scikit-learn), no LLM |
| **Diagnosis** | Ranks root-cause candidates from logs, metrics and the dependency graph. Every claim cites **evidence ids** (e.g. `inventory-LOG-11`, `metric:inventory:dependency_up:redis`) and lists its **uncertainties**. Citing evidence that was not collected rejects the output. | LLM (Gemini) + NetworkX |
| **Planning** | Proposes recovery options (restart, roll back a test/fault configuration, or deliberately do nothing) and records whether each is allowed for the target service. It never executes anything. | LLM |
| **Safety** | Checks the proposed action against predefined policies; fails closed. | **Rules only — the LLM has no say** |
| **Recovery** | Forwards an approved action to the recovery executor. No shell, no Docker access. | — |
| **Verification** | Re-runs health checks and the **real checkout transaction** (status *and* latency) until it passes several times in a row or times out. A recovery that did not remove the failure is never reported as a success. | Health + transaction checks |

All agents share one **`IncidentState`** (validated with Pydantic, stored in SQLite):

```json
{
  "incident_id": "INC-001",
  "system_id": "commerce-demo",
  "affected_services": ["gateway", "order", "inventory"],
  "symptoms": ["inventory: dependency 'redis' unreachable (dependency_up=0)", "..."],
  "root_cause_candidates": [
    {"service": "redis", "reason": "...", "evidence_ids": ["inventory-LOG-11", "metric:inventory:dependency_up:redis"]}
  ],
  "proposed_action": {"type": "restart", "target": "demo-redis"},
  "safety_decision": "approved",
  "recovery_status": "executed",
  "verification_status": "passed"
}
```

## Incident workflow

```mermaid
flowchart TD
    F[Failure in a microservice] --> M[Monitoring Agent]
    M --> D[Diagnosis Agent]
    D --> P[Planning Agent]
    P --> S{Safety Agent:<br/>is it safe?}
    S -- No --> STOP[Stop the intervention and report]
    S -- Yes --> R[Recovery Agent]
    R --> V[Verification Agent]
    V --> OK{Is the system<br/>really fixed?}
    OK -- Yes --> REC[Record success and evidence]
    OK -- No --> RETRY{Is a new attempt safe?}
    RETRY -- Yes --> D
    RETRY -- No --> STOP
```

The number of analysis attempts and recovery attempts is limited in the YAML, so the loop always ends.

## Safety by design

Defence in depth — the LLM can *suggest*, it can never *act*:

1. **Rule-based Safety Agent.** An action is approved only if every policy passes: the action type is permitted,
   it is in the target service's `allowed_actions`, the service is not protected, the container is a managed demo
   container, the diagnosis has evidence, the target is one of the diagnosed candidates, and the recovery attempt
   limit is not reached. If anything cannot be verified, it **rejects** (fails closed). Every rule and its result
   is recorded.
2. **Separate recovery executor.** The only process that talks to Docker (Python Docker SDK). It accepts only typed
   JSON requests (`restart`, `rollback_config`, `no_action`), **re-checks the allow-list and the
   `faultproof.managed=true` label itself**, has no endpoint that runs commands, refuses non-JSON requests and
   writes every request — including rejected ones — to an audit log.
3. **Evidence checks.** Diagnosis output must cite evidence that was actually collected; invalid or incomplete LLM
   output never reaches the next agent.
4. **Independent verification.** Success means "the real transaction works and is fast again", not "the command ran".

```yaml
# systems/commerce.yaml (excerpt)
safety:
  allowed_action_types: [restart, rollback_config]
  protected_services: []
  require_managed_container: true
  require_evidence: true
  require_target_in_candidates: true
  max_recovery_attempts: 2
```

Since then, more layers sit in front of the Safety Agent (strategy selection, the counterfactual simulator, the
risk gate with human approval and the `ActionGate`): see [FEATURES.md](FEATURES.md). The phase 4 completion test
switches the first two off in its forced-plan scenarios so that it still shows the Safety and Verification agents
blocking and catching a bad plan on their own.

## Sector-independent by configuration

Nothing in the agent code is specific to the demo shop. A system is described in `systems/*.yaml`:

```yaml
system_id: commerce-demo
services:
  - id: inventory
    container: demo-inventory
    health_url: http://127.0.0.1:8102/health
    logs_url: http://127.0.0.1:8102/logs
    dependencies: [redis]
    allowed_actions: [restart, rollback_config]
  - id: redis
    kind: datastore
    container: demo-redis
    allowed_actions: [restart]
verification:
  endpoint: http://127.0.0.1:8100/checkout-test
  expected_status: 200
  max_latency_s: 1.0
```

To watch another HTTP + Docker application, write another file like this one. (Systems with other kinds of
metrics or recovery mechanisms may need a new adapter.)
