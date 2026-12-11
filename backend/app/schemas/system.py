"""Schemas for system definitions (``systems/*.yaml``) and health status."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator

ActionType = Literal["restart", "rollback_config", "rollback_deployment"]
Criticality = Literal["low", "medium", "high"]
ServiceKind = Literal["http", "datastore", "worker"]
HealthState = Literal["healthy", "unhealthy", "unreachable", "unknown"]


class ServiceConfig(BaseModel):
    id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")
    kind: ServiceKind = "http"
    container: str | None = None
    base_url: HttpUrl | None = None
    health_url: HttpUrl | None = None
    logs_url: HttpUrl | None = None
    release_url: HttpUrl | None = Field(
        None, description="Release endpoint of the service (GET: current/previous/history; POST <release_url>/rollback: back to the previous release). "
        "Optional: a service without it has no 'recent change' evidence and cannot use rollback_deployment."
    )
    dependencies: list[str] = Field(default_factory=list)
    allowed_actions: list[ActionType] = Field(default_factory=list)
    criticality: Criticality = Field("medium", description="How costly it is to interrupt this service (feeds the risk level).")


class VerificationConfig(BaseModel):
    endpoint: HttpUrl
    expected_status: int = 200
    settle_s: float = Field(3.0, ge=0, description="Pause after a recovery action before checking.")
    timeout_s: float = Field(30.0, gt=0, description="How long to keep checking before declaring failure.")
    interval_s: float = Field(2.0, gt=0, description="Pause between two checks.")
    required_passes: int = Field(2, ge=1, description="Consecutive fully-healthy checks needed to pass.")
    max_latency_s: float | None = Field(
        None, gt=0, description="The real transaction must also finish within this time (a slow system is not healthy)."
    )


class AnomalyConfig(BaseModel):
    """Learned anomaly detection (Isolation Forest) next to the thresholds. Off unless a system turns it on.

    One model per service learns what NORMAL looks like from the system's own healthy history (5xx share, p95 latency and request rate
    together); open incidents and threshold breaches are left out of the training data. Nothing here knows what the system does.
    """

    enabled: bool = False
    detect: bool = Field(True, description="An anomaly is a Monitoring finding (counted like a threshold breach). False: scored and reported only (shadow mode).")
    train_lookback_s: float = Field(3600.0, ge=300, description="History the models learn from (read from Prometheus).")
    step_s: float | None = Field(None, gt=0, description="Spacing of the training samples (default: the monitoring interval).")
    min_train_samples: int = Field(60, ge=20, description="Fewer healthy samples for a service: no model, no verdict for it.")
    retrain_s: float = Field(600.0, ge=30, description="The models are re-fitted this often from the newest history.")
    exclude_recent_s: float = Field(60.0, ge=0, description="The newest history is not trained on (a fault that is just starting must not become 'normal').")
    contamination: float = Field(0.01, gt=0, lt=0.5, description="Share of the training samples the model may call unusual (sets the score cut-off).")
    n_estimators: int = Field(200, ge=10, le=1000)
    min_error_ratio_change: float = Field(0.02, ge=0, description="The 5xx share must exceed its usual level by at least this much to count.")
    min_latency_change_s: float = Field(0.05, ge=0, description="The p95 latency must exceed its usual level by at least this much to count.")
    min_duration_s: float | None = Field(None, ge=0, description="A service must stay anomalous this long before it is a finding (default: the monitoring window). "
                                         "A short burst of slow requests keeps the window's p95 high for exactly one window; a fault lasts longer.")


class MonitoringConfig(BaseModel):
    """Thresholds and cadence for the Monitoring Agent (per system, from YAML)."""

    interval_s: float = Field(10.0, gt=0, description="Seconds between checks.")
    window: str = Field("30s", pattern=r"^\d+[smh]$", description="Prometheus range window for rates.")
    error_rate_threshold: float = Field(0.2, ge=0, le=1, description="5xx fraction above which a service is faulty.")
    p95_latency_s: float | None = Field(1.0, gt=0, description="p95 latency (seconds) above which a service is faulty.")
    min_requests: int = Field(5, ge=1, description="Minimum requests in the window before rates are trusted.")
    confirm_checks: int = Field(2, ge=1, description="Consecutive bad checks required to open an incident.")
    resolve_checks: int = Field(3, ge=1, description="Consecutive clean checks required to resolve an incident.")
    anomaly: AnomalyConfig = Field(default_factory=AnomalyConfig, description="Learned anomaly detection next to the thresholds (off by default).")


class ResourceSignal(BaseModel):
    """A saturation signal: ``used / limit`` of some resource of a service, both read from Prometheus (one series per ``service`` label).

    Nothing here knows what the resource is: a connection pool, memory and a thread pool are all "used out of a limit". At or above
    ``saturation`` it is evidence (measured, read-only) for the Diagnosis Agent and, when ``warn`` is set, a signal the predictive layer watches.
    """

    id: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    label: str = Field("", description="Human-readable name, e.g. 'connection pool'.")
    used: str = Field(description="PromQL (instant) of the amount in use, one series per service.")
    limit: str = Field(description="PromQL of the limit, one series per service.")
    saturation: float = Field(0.9, gt=0, le=1, description="used/limit at or above this is saturated.")
    unit: str = ""
    services: list[str] = Field(default_factory=list, description="Only these services (empty: every service the query returns).")


class AnalysisConfig(BaseModel):
    """Limits for the Orchestrator and the Diagnosis Agent (per system, from YAML)."""

    max_analysis_attempts: int = Field(2, ge=1, description="Attempts per agent before the analysis is marked failed.")
    log_limit_per_service: int = Field(20, ge=1, le=500, description="Newest log records collected per service.")
    log_min_level: Literal["WARNING", "ERROR"] = "WARNING"
    recent_change_window_s: float = Field(900.0, gt=0, le=86400, description="A release that became active within this long before now is 'a recent change' (evidence); an older one is not mentioned.")
    resources: list["ResourceSignal"] = Field(default_factory=list, description="Saturation signals (pool, memory...) read as measured evidence.")
    multi_fault: bool = Field(False, description="Separate independent root causes inside one incident and recover them one by one.")
    max_faults: int = Field(4, ge=1, le=8, description="Faults handled automatically per incident; the rest need attention.")
    max_reanalysis: int = Field(2, ge=0, le=5, description="New analyses after an incident gained new failing services.")
    deterministic_fallback: bool = Field(
        False, description="If the model is unreachable, Diagnosis falls back to a rule-based, read-only root-cause ranking."
    )
    hypothesis_testing: bool = Field(False, description="Weigh rival root-cause hypotheses and run read-only tests.")
    max_hypothesis_rounds: int = Field(2, ge=1, le=3, description="Upper bound of test rounds (no endless loops).")
    min_conclusive_score: float = Field(0.35, ge=0, le=1, description="Below this the diagnosis is inconclusive.")
    separation_margin: float = Field(0.15, ge=0, le=1, description="Top two closer than this (and not clearly strong) = inconclusive.")
    quality_sufficient: float = Field(0.55, ge=0, le=1, description="Evidence quality score from which a hypothesis' evidence counts as sufficient (see rca/quality.py).")
    quality_weak: float = Field(0.30, ge=0, le=1, description="Below this evidence quality the diagnosis is inconclusive, whatever the heuristic score says.")


class RiskPolicy(BaseModel):
    """When a recovery action may run without a human (rule-based; the LLM has no say)."""

    auto_approve_up_to: Literal["low", "medium", "high"] = Field(
        "high", description="Allowed actions up to this risk level run automatically; riskier ones wait for a human."
    )
    approval_timeout_s: float = Field(300.0, gt=0, le=3600, description="An unanswered request expires (and nothing runs).")


class SafetyConfig(BaseModel):
    """Policies the Safety Agent enforces (rule-based; the LLM has no say)."""

    allowed_action_types: list[ActionType] = Field(default_factory=lambda: ["restart", "rollback_config"])
    protected_services: list[str] = Field(default_factory=list, description="Never touched automatically.")
    require_managed_container: bool = True
    require_evidence: bool = True
    require_target_in_candidates: bool = True
    max_recovery_attempts: int = Field(2, ge=1, description="Recovery actions per incident, retries included.")
    risk: RiskPolicy = Field(default_factory=RiskPolicy)


class TracingConfig(BaseModel):
    """Where this system's distributed traces can be read (Jaeger query API). Optional: without it nothing changes."""

    jaeger_url: HttpUrl = Field(description="Jaeger query API, e.g. http://127.0.0.1:16686")
    jaeger_ui_url: HttpUrl | None = Field(None, description="Base URL for \"open in Jaeger\" links (default: jaeger_url).")
    entry_service: str | None = Field(None, description="Service whose traces are read (default: the top-most affected service).")
    lookback_s: int = Field(300, ge=10, le=3600)
    max_traces: int = Field(20, ge=1, le=100)


class StrategyWeights(BaseModel):
    """Weights of the comparison score (relative; only their proportions matter). The score ranks alternatives that already passed every hard
    safety rule: it is a transparent comparison, NOT a probability of success."""

    simulation: float = Field(40, ge=0, le=100, description="What the counterfactual simulation measured (neutral when it could not tell).")
    risk: float = Field(20, ge=0, le=100, description="Risk points of the real intervention (lower is better).")
    blast_radius: float = Field(10, ge=0, le=100, description="Services that depend on the target and would see the interruption.")
    evidence: float = Field(10, ge=0, le=100, description="How well the diagnosis supports the target (confidence, inconclusive diagnoses count less).")
    history: float = Field(6, ge=0, le=100, description="Similar past incidents (capped: a past success is a hint, never proof).")
    health: float = Field(6, ge=0, le=100, description="Is the target part of the failing part of the system right now?")
    recovery_time: float = Field(4, ge=0, le=100, description="Measured recovery time in the sandbox (neutral when not measured).")
    slo: float = Field(8, ge=0, le=100, description="Does the action address a service that misses its SLO (or one whose dependants do)? Counted only when SLO evidence exists.")
    reversibility: float = Field(4, ge=0, le=100, description="Can the action be undone (a configuration rollback can, a restart cannot).")
    learned: float = Field(6, ge=0, le=100, description="VERIFIED outcomes of earlier recoveries of this system under comparable conditions (shrunk towards neutral; counted only when such outcomes exist).")
    cross: float = Field(3, ge=0, le=100, description="VERIFIED outcomes of OTHER systems that passed the negative-transfer checks (counted only when such outcomes exist; a small, capped hint).")


class AdaptiveConfig(BaseModel):
    """Adaptive recovery optimization: learning from verified outcomes and the conditions under which the system chooses NOT to act."""

    enabled: bool = True
    learning_prior: float = Field(2.0, ge=0, le=20, description="Pseudo-observations pulling the learned signal to neutral: one past success can never dominate.")
    min_outcomes_to_abstain: int = Field(2, ge=1, le=20, description="Trusted, comparable, action-attributable failures (and no success) before every alternative counts as 'repeatedly failed'.")
    repeat_limit: int = Field(2, ge=1, le=10, description="The same action having failed this many times in ONE incident ends automatic recovery for it (NEEDS_ATTENTION).")
    max_simulation_mismatches: int = Field(2, ge=1, le=10, description="Simulated RECOVERED but really not verified, this many times: the simulation is not trusted for this incident any more.")
    abstain_without_evidence: bool = True


SIMILARITY_DIMENSIONS = ("cause_kind", "symptoms", "topology", "affected_kinds", "criticality", "async_profile", "data_loss", "slo", "evidence")


class CrossSystemConfig(BaseModel):
    """Cross-System Intelligence (Feature 12). Everything is OFF by default: a system neither shares its verified outcomes nor learns from others unless it says so.

    A transfer needs BOTH sides: the source ``share_outcomes`` and the target ``learn_from_others``, the same ``organization`` (tenant boundary) and, when the
    target lists ``allowed_sources``, the source being one of them. A transferred experience is a small, capped hint for comparing alternatives; it never approves,
    executes or relaxes anything, and the target's own Safety Agent, allow-lists, simulation and human approval apply as if it did not exist.
    """

    enabled: bool = False
    organization: str = Field("default", pattern=r"^[A-Za-z0-9_.-]+$", description="Tenant boundary: experience never crosses organizations.")
    share_outcomes: bool = Field(False, description="Let other systems of the same organization learn from this system's VERIFIED outcomes (abstract features only).")
    learn_from_others: bool = Field(False, description="Use verified outcomes of other systems as a hint when comparing recovery alternatives.")
    allowed_sources: list[str] = Field(default_factory=list, description="Only these system ids may be learned from (empty = any system of the organization that shares).")
    weights: dict[str, float] = Field(default_factory=dict, description="Override of the similarity weights (dimension -> weight); unknown dimensions are refused.")
    min_similarity: float = Field(0.6, ge=0, le=1, description="Experiences less similar than this are not used.")
    min_dimensions: int = Field(4, ge=1, le=12, description="At least this many similarity dimensions must be known on both sides (no match is invented from sparse data).")
    min_sources: int = Field(2, ge=1, le=20, description="Distinct source incidents needed before a transferred SUCCESS counts at all (a transferred failure counts from one).")
    max_age_days: float = Field(180.0, gt=0, le=3650, description="Older experience is stale and is not used.")
    max_influence: float = Field(0.5, ge=0, le=1, description="Upper bound of the transferred signal (|net|).")
    prior: float = Field(3.0, ge=0, le=20, description="Pseudo-observations pulling the transferred signal to neutral.")

    @field_validator("weights")
    @classmethod
    def _known_weights(cls, v: dict[str, float]) -> dict[str, float]:
        unknown = set(v) - set(SIMILARITY_DIMENSIONS)
        if unknown or any(w < 0 for w in v.values()):
            raise ValueError(f"cross_system.weights: unknown dimensions {sorted(unknown)} or negative weight (known: {list(SIMILARITY_DIMENSIONS)})")
        return v


class StrategyConfig(BaseModel):
    """Intelligent recovery strategy selection: how alternatives are compared and how far a recovery may go on."""

    adaptive: AdaptiveConfig = Field(default_factory=AdaptiveConfig)

    enabled: bool = True
    weights: StrategyWeights = Field(default_factory=StrategyWeights)
    history_min_similarity: float = Field(0.5, ge=0, le=1, description="Past incidents less similar than this are ignored.")
    max_total_recovery_s: float = Field(900.0, gt=0, le=86400, description="No further recovery round starts after this long since the first recovery action of the incident.")
    max_strategies: int = Field(6, ge=1, le=10)


class SimulationConfig(BaseModel):
    """Counterfactual Recovery Simulator: how recovery plans are tried in a throw-away copy of this system BEFORE the real one is touched.

    Everything the simulator needs to know about the system is here (no service name appears in the code). A system without this
    section, or with ``enabled: false``, is never simulated: its plans go straight to the Safety Agent, exactly as before.
    """

    enabled: bool = False
    compose_file: str = Field("compose.sim.yaml", pattern=r"^[A-Za-z0-9_.-]+(/[A-Za-z0-9_.-]+)*$", description="Sandbox compose file, relative to the repository root.")
    services: dict[str, str] = Field(default_factory=dict, description="Service id -> service name in the sandbox compose file. A service not listed here cannot be simulated.")
    container_port: int = Field(8000, ge=1, le=65535, description="Port of the HTTP services inside their sandbox containers.")
    entry_path: str = Field("/", description="Path of the real transaction on the entry service (the sandbox copy of verification.endpoint).")
    entry_service: str = Field(description="Service id whose sandbox endpoint receives the test transactions.")
    fault_state_path: str | None = Field("/chaos", description="Read-only path on which a service reports an injected fault configuration; used to reproduce it. None = not reproducible.")
    fault_fields: list[str] = Field(default_factory=lambda: ["error_rate", "latency_ms"], description="Fields of that document that, when non-zero, mean a fault is active.")
    requests: int = Field(20, ge=5, le=200, description="Test transactions per measurement.")
    request_interval_s: float = Field(0.15, ge=0, le=2)
    max_error_rate: float = Field(0.05, ge=0, le=1, description="A measurement above this error rate is not healthy.")
    verify_settle_s: float = Field(0.5, ge=0, le=30, description="Pause before the Verification Agent checks the sandbox after the last step.")
    verify_interval_s: float = Field(1.5, gt=0, le=30)
    startup_timeout_s: float = Field(90.0, gt=0, le=600)
    recovery_timeout_s: float = Field(30.0, gt=0, le=300, description="How long a simulated plan may take to make the sandbox healthy.")
    plan_timeout_s: float = Field(180.0, gt=0, le=900, description="Upper bound of one plan's whole simulation (start, reproduce, apply, verify, clean up).")
    total_timeout_s: float = Field(480.0, gt=0, le=3600, description="Upper bound of all simulations of one incident round.")
    max_candidates: int = Field(3, ge=1, le=6, description="Alternative plans simulated per round.")
    max_parallel: int = Field(1, ge=1, le=4, description="Sandboxes that may exist at the same time on this machine (all incidents together): the candidate plans of one round are simulated side by side up to this number.")
    on_unsupported: Literal["proceed", "block"] = Field(
        "proceed",
        description="If nothing could be simulated (fault not reproducible, Docker missing...): 'proceed' = the unchanged pipeline "
        "(Safety, risk, approval) runs with the original plan and the report says it was NOT simulated; 'block' = no automatic action.",
    )

    @model_validator(mode="after")
    def _check(self) -> "SimulationConfig":
        if self.enabled and self.entry_service not in self.services:
            raise ValueError(f"simulation.entry_service '{self.entry_service}' is not listed in simulation.services")
        if ".." in self.compose_file.split("/"):
            raise ValueError("simulation.compose_file must stay inside the repository")
        if not self.entry_path.startswith("/"):
            raise ValueError("simulation.entry_path must start with '/'")
        return self


class SloTargets(BaseModel):
    """What "good enough for the user" means. Every system (and every service) sets its own: nothing here is a universal value."""

    availability: float = Field(0.99, gt=0, le=1, description="Share of requests that must NOT fail with a 5xx.")
    max_error_rate: float | None = Field(None, ge=0, le=1, description="Highest acceptable 5xx share (default: 1 - availability).")
    p95_latency_s: float | None = Field(0.5, gt=0, description="p95 latency target (seconds); None = no latency target.")
    p99_latency_s: float | None = Field(None, gt=0)
    min_requests: int = Field(20, ge=1, description="Fewer requests than this in the window: no verdict at all (neither breach nor success).")


class SloOverride(BaseModel):
    """Per-service deviation from the system's targets (only the given fields change)."""

    availability: float | None = Field(None, gt=0, le=1)
    max_error_rate: float | None = Field(None, ge=0, le=1)
    p95_latency_s: float | None = Field(None, gt=0)
    p99_latency_s: float | None = Field(None, gt=0)
    min_requests: int | None = Field(None, ge=1)


class SloConfig(BaseModel):
    """Service-level objectives of a system. Read by Monitoring (detect), Diagnosis/Planning (context) and Verification (recovery check)."""

    enabled: bool = True
    detect: bool = Field(True, description="A confirmed SLO breach counts as a finding of the Monitoring Agent (opens/extends an incident).")
    verify: bool = Field(True, description="After a recovery the Verification Agent also measures the SLO, not only /health.")
    targets: SloTargets = Field(default_factory=SloTargets)
    services: dict[str, SloOverride] = Field(default_factory=dict)
    evaluation_window: str = Field("1m", pattern=r"^\d+[smh]$", description="Prometheus window of one evaluation: short blips are averaged out.")
    budget_window: str = Field("1h", pattern=r"^\d+[smh]$", description="Window over which the error budget is counted.")
    breach_confirm: int = Field(2, ge=1, le=20, description="Consecutive breaching evaluations before a breach is real (a one-evaluation blip is only logged as transient).")
    stabilization_s: float = Field(20.0, ge=0, le=3600, description="After a recovery the objectives must hold for this long before it counts as recovered.")
    verify_interval_s: float = Field(0.5, gt=0, le=60, description="Pause between two verification requests.")
    verify_min_requests: int = Field(8, ge=1, le=1000, description="Fewer verification requests than this in the stabilization window: INCONCLUSIVE.")


class AsyncMetrics(BaseModel):
    """Names of the Prometheus metrics that describe a job queue and its worker. Every one is optional: a signal that is not exported is
    reported as "not measured", never guessed. Series are selected by the ``service`` label of the worker service."""

    queue_depth: str | None = None  # gauge: jobs waiting
    oldest_pending_age_s: str | None = None  # gauge: age of the oldest waiting job (0 for an empty queue)
    heartbeat_ts: str | None = None  # gauge: unix time of the worker's last heartbeat
    last_success_ts: str | None = None  # gauge: unix time of the last successfully completed job
    processed: str | None = None  # counter with a result label: jobs finished (done / failed)
    retried: str | None = None  # counter: failed jobs put back on the queue
    result_label: str = "result"
    done_value: str = "done"
    failed_value: str = "failed"
    job_method: str | None = Field("JOB", description="Value of the generic HTTP-metric ``method`` label under which the worker records every job (duration histogram); null = not recorded.")


class AsyncThresholds(BaseModel):
    heartbeat_max_age_s: float = Field(10.0, gt=0, description="A heartbeat older than this means the worker is not running its loop.")
    stuck_after_s: float = Field(20.0, gt=0, description="The oldest waiting job is older than this AND nothing completed: the worker takes no work.")
    min_backlog: int = Field(10, ge=1, description="Jobs waiting before a growing queue counts as a backlog (a short burst below this is normal).")
    min_jobs: int = Field(4, ge=1, description="Fewer finished jobs than this in the window: failure/retry ratios are not judged.")
    retry_ratio: float = Field(0.3, ge=0, le=1, description="Share of attempts that are retries before 'retry loop' is reported.")
    failure_ratio: float = Field(0.5, ge=0, le=1, description="Share of finished jobs that failed before 'jobs failing' is reported.")
    slow_p95_s: float | None = Field(None, gt=0, description="p95 job duration above this is 'slow processing' (null: not judged).")


class AsyncVerify(BaseModel):
    """Verification of an asynchronous recovery with a real synthetic job: submit, see it queued, see it processed, measure the wait."""

    enabled: bool = True
    submit_url: HttpUrl
    method: Literal["POST", "PUT"] = "POST"
    body: dict[str, Any] = Field(default_factory=dict)
    id_field: str = "id"
    status_url: str = Field(description="URL of one job's status; ``{id}`` is replaced by the job id.")
    status_field: str = "status"
    queued_values: list[str] = Field(default_factory=lambda: ["queued", "pending", "processing"])
    done_values: list[str] = Field(default_factory=lambda: ["done"])
    failed_values: list[str] = Field(default_factory=lambda: ["failed"])
    jobs: int = Field(2, ge=1, le=10)
    max_wait_s: float = Field(10.0, gt=0, le=300, description="A job that is not done after this long is not processed in time.")
    soft_wait_s: float | None = Field(None, gt=0, description="A job that is done, but only after more than this, makes the recovery SLO_DEGRADED (null: not judged).")
    poll_interval_s: float = Field(0.25, gt=0, le=10)


class AsyncConfig(BaseModel):
    """Asynchronous processing (a queue and a worker): only systems that have one declare this section; nothing here is mandatory elsewhere."""

    enabled: bool = True
    detect: bool = Field(True, description="A confirmed async failure (stalled worker, growing backlog, ...) is a finding of the Monitoring Agent.")
    worker: str = Field(description="Service id of the worker.")
    queue: str | None = Field(None, description="Service id of the queue / broker, when it is a component of its own.")
    queue_persistent: bool = Field(False, description="Does the queue keep its jobs across a restart? When False, restarting it drops every waiting job (a risk factor).")
    window: str = Field("30s", pattern=r"^\d+[smh]$")
    confirm: int = Field(2, ge=1, le=20, description="Consecutive evaluations that must show a condition before it is a finding (a burst is not a fault).")
    metrics: AsyncMetrics = Field(default_factory=AsyncMetrics)
    thresholds: AsyncThresholds = Field(default_factory=AsyncThresholds)
    verify: AsyncVerify | None = None


class DurabilityConfig(BaseModel):
    """Crash-proof orchestration: how long a worker owns a run, how often an interrupted run may be resumed, how long a service stays locked."""

    lease_s: float = Field(30.0, gt=0, le=3600, description="A run belongs to the worker that refreshes its lease; after this long without a heartbeat it counts as interrupted.")
    max_resumes: int = Field(3, ge=0, le=20, description="An incident whose run was interrupted more often than this is not resumed again (needs a person).")
    lock_ttl_s: float = Field(120.0, gt=0, le=3600, description="One recovery action per service at a time; an unrefreshed lock expires after this long.")
    reconcile_unknown: Literal["hold", "verify"] = Field("verify", description="An action whose result is unknown: 'verify' = check the system read-only and report; 'hold' = wait for a person.")


class PredictiveMetric(BaseModel):
    """An extra, system-specific metric the predictive layer may watch (PromQL returning one series per service, label ``service``)."""

    name: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    promql: str = Field(description="Range-queryable PromQL; the system label scope is applied to known metric names only, so name the series fully.")
    direction: Literal["up_bad", "down_bad"] = "up_bad"
    unit: str = ""
    threshold: float | None = Field(None, description="The value at which the metric counts as degraded (null: only the trend and the baseline deviation are judged).")
    services: list[str] = Field(default_factory=list, description="Only these services (empty: every service the query returns).")
    kind: str = Field("custom_trend", pattern=r"^[a-z][a-z0-9_]*$", description="Kind of degradation (e.g. memory_growth): selects the advice text of the warning.")
    min_level: float = Field(0.0, ge=0, description="A current value below this is too small to matter however it moved.")
    floor: float = Field(0.0, ge=0, description="Smallest believable spread of the metric.")


class PredictiveConfig(BaseModel):
    """Predictive Failure Detection (Feature 13). Off unless a system turns it on. An early warning is NOT an incident: nothing here ever starts a recovery."""

    enabled: bool = False
    interval_s: float = Field(15.0, ge=1, description="Seconds between two evaluations.")
    fast_interval_s: float = Field(5.0, ge=1, description="Bounded, read-only faster evaluation while a warning is active.")
    max_fast_cycles: int = Field(40, ge=0, description="At most this many fast evaluations in a row, then the normal interval applies again.")
    lookback_s: float = Field(900.0, ge=60, description="History read from Prometheus for every evaluation.")
    step_s: float = Field(15.0, ge=1, description="Resolution of the history queries (also the expected spacing of the samples).")
    rate_window: str = Field("30s", pattern=r"^\d+[smh]$")
    min_samples: int = Field(12, ge=4, description="Fewer samples than this: no judgement (insufficient data).")
    max_staleness_s: float = Field(60.0, gt=0, description="The newest sample is older than this: the data is stale and is not judged.")
    min_coverage: float = Field(0.7, gt=0, le=1, description="Share of the expected samples that must be present (gaps are not interpolated).")
    horizons_min: list[float] = Field(default_factory=lambda: [5.0, 15.0, 30.0], description="Forecast horizons in minutes (only those the data can support are used).")
    max_horizon_ratio: float = Field(1.5, gt=0, le=5, description="A horizon may be at most this multiple of the history the trend was fitted on.")
    confirm_cycles: int = Field(3, ge=1, description="Consecutive evaluations that must show a signal before a warning exists (no alarm from one measurement).")
    clear_cycles: int = Field(3, ge=1, description="Consecutive evaluations without the signal before a warning is closed (hysteresis).")
    cooldown_s: float = Field(300.0, ge=0, description="After a warning closed, the same signal opens a new one only after this long - unless it is clearly worse.")
    warmup_s: float = Field(60.0, ge=0, description="A service whose series (re)started more recently than this is not judged.")
    transient_s: float = Field(45.0, ge=0, description="A deviation shorter than this is a burst, not a trend.")
    min_rel_change: float = Field(0.25, gt=0, description="A trend must change the value by this share of its baseline over the fitted window.")
    warn_proximity: float = Field(0.6, gt=0, description="Share of a threshold at which a rising metric counts as approaching it.")
    expire_grace_s: float = Field(0.0, ge=0)
    metrics: list[str] = Field(default_factory=list, description="Built-in metric names to watch (empty: every one the system exports).")
    extra_metrics: list[PredictiveMetric] = Field(default_factory=list)


class SystemConfig(BaseModel):
    model_config = ConfigDict(populate_by_name=True)  # the YAML key is `async`, the attribute `async_work` (a reserved word)

    system_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")
    name: str
    description: str = ""
    prometheus_url: HttpUrl | None = None
    prometheus_system_label: str | None = "system"  # scrape-target label holding the system id; every query is restricted to it (null: one system per Prometheus)
    monitoring: MonitoringConfig | None = None
    analysis: AnalysisConfig = Field(default_factory=AnalysisConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)
    services: list[ServiceConfig] = Field(min_length=1)
    verification: VerificationConfig
    tracing: TracingConfig | None = None
    simulation: SimulationConfig | None = None
    strategy: StrategyConfig = Field(default_factory=StrategyConfig)
    cross_system: CrossSystemConfig = Field(default_factory=CrossSystemConfig)
    durability: DurabilityConfig = Field(default_factory=DurabilityConfig)
    slo: SloConfig | None = None
    async_work: AsyncConfig | None = Field(None, alias="async")  # queue + worker systems only
    predictive: PredictiveConfig | None = None  # Feature 13: early warnings (read-only; never starts a recovery)

    @model_validator(mode="after")
    def _check_graph(self) -> "SystemConfig":
        ids = [s.id for s in self.services]
        duplicates = {i for i in ids if ids.count(i) > 1}
        if duplicates:
            raise ValueError(f"duplicate service ids: {sorted(duplicates)}")

        known = set(ids)
        for svc in self.services:
            unknown = set(svc.dependencies) - known
            if unknown:
                raise ValueError(f"service '{svc.id}' depends on unknown services: {sorted(unknown)}")
            if svc.id in svc.dependencies:
                raise ValueError(f"service '{svc.id}' depends on itself")

        if self.tracing and self.tracing.entry_service and self.tracing.entry_service not in known:
            raise ValueError(f"tracing.entry_service names unknown service '{self.tracing.entry_service}'")
        unknown_protected = set(self.safety.protected_services) - known
        if unknown_protected:
            raise ValueError(f"safety.protected_services names unknown services: {sorted(unknown_protected)}")

        if self.slo and (set(self.slo.services) - known):
            raise ValueError(f"slo.services names unknown services: {sorted(set(self.slo.services) - known)}")
        if self.simulation and (set(self.simulation.services) - known):
            raise ValueError(f"simulation.services names unknown services: {sorted(set(self.simulation.services) - known)}")
        if self.async_work is not None:
            wanted = [self.async_work.worker, *([self.async_work.queue] if self.async_work.queue else [])]
            if set(wanted) - known:
                raise ValueError(f"async names unknown services: {sorted(set(wanted) - known)}")
        cycle = _find_cycle({s.id: s.dependencies for s in self.services})
        if cycle:
            raise ValueError(f"dependency cycle: {' -> '.join(cycle)}")
        return self

    def slo_targets(self, service_id: str) -> SloTargets | None:
        """The effective targets of one service (system defaults + its own overrides); None when the system has no SLO."""
        if self.slo is None or not self.slo.enabled:
            return None
        override = self.slo.services.get(service_id)
        if override is None:
            return self.slo.targets
        return self.slo.targets.model_copy(update=override.model_dump(exclude_none=True))

    def service(self, service_id: str) -> ServiceConfig | None:
        return next((s for s in self.services if s.id == service_id), None)


def _find_cycle(graph: dict[str, list[str]]) -> list[str] | None:
    visiting: set[str] = set()
    done: set[str] = set()
    path: list[str] = []

    def visit(node: str) -> list[str] | None:
        if node in done:
            return None
        if node in visiting:
            return path[path.index(node):] + [node]
        visiting.add(node)
        path.append(node)
        for dep in graph.get(node, []):
            found = visit(dep)
            if found:
                return found
        path.pop()
        visiting.discard(node)
        done.add(node)
        return None

    for start in graph:
        found = visit(start)
        if found:
            return found
    return None


class ServiceHealth(BaseModel):
    service_id: str
    state: HealthState
    http_status: int | None = None
    latency_ms: float | None = None
    detail: str | None = None


class SystemStatus(BaseModel):
    system_id: str
    checked_at: str
    services: list[ServiceHealth]
    verification_ok: bool | None = None
    verification_status: int | None = None
    verification_latency_ms: float | None = None
