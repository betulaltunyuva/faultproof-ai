export type HealthState = 'healthy' | 'unhealthy' | 'unreachable' | 'unknown'

export interface ServiceConfig {
  id: string
  kind: 'http' | 'datastore' | 'worker'
  container: string | null
  dependencies: string[]
  allowed_actions: string[]
}

export interface MonitoringConfig {
  error_rate_threshold: number
  p95_latency_s: number | null
}

export interface SystemConfig {
  system_id: string
  name: string
  description: string
  monitoring: MonitoringConfig | null
  services: ServiceConfig[]
}

export interface ServiceHealth {
  service_id: string
  state: HealthState
  http_status: number | null
  latency_ms: number | null
  detail: string | null
}

export interface SystemStatus {
  system_id: string
  checked_at: string
  services: ServiceHealth[]
  verification_ok: boolean | null
  verification_status: number | null
  verification_latency_ms: number | null
}

export interface RootCauseCandidate {
  service: string
  reason: string
  evidence_ids: string[]
}

export interface ProposedAction {
  type: 'restart' | 'rollback_config' | 'rollback_deployment' | 'no_action'
  target: string | null
}

export type RecoveryState = 'FULLY_RECOVERED' | 'PARTIALLY_RECOVERED' | 'FAILED' | 'NEEDS_ATTENTION' | 'INCONCLUSIVE'
export interface Fault {
  fault_id: string
  root_cause: string
  affected_services: string[]
  evidence_ids: string[]
  contradicting: string[]
  masked_by: string[]
  model_named: boolean
  first_seen_at: string | null
  status: 'detected' | 'planned' | 'awaiting_approval' | 'recovering' | 'recovered' | 'failed' | 'needs_attention' | 'inconclusive'
  action: ProposedAction | null
  rationale: string
  expected_impact: string
  depends_on: string[]
  risk_level: string | null
  safety_decision: string
  recovery_status: string
  verification_status: string
  verification_summary: string
  attempts: number
  notes: string[]
}

export interface Incident {
  faults: Fault[]
  recovery_state: RecoveryState | null
  state_reconciled?: string | null
  service_first_seen: Record<string, string>
  incident_id: string
  system_id: string
  affected_services: string[]
  symptoms: string[]
  root_cause_candidates: RootCauseCandidate[]
  proposed_action: ProposedAction | null
  safety_decision: string
  recovery_status: string
  verification_status: string
  status: 'open' | 'resolved'
  detected_at: string
  updated_at: string
  resolved_at: string | null
  /** Monitoring's first failing check of the streak that opened the incident (older records: absent). */
  first_bad_at?: string | null
}

export type Json = Record<string, unknown>

export interface AgentDecision {
  id: number
  incident_id: string
  agent: string
  attempt: number
  round: number
  status: 'ok' | 'invalid_output' | 'error'
  input_summary: Json
  output: Json
  created_at: string
}

export interface SeriesPoint {
  t: number
  error_rate: number | null
  p95_latency_s: number | null
}

export interface MetricsHistory {
  system_id: string
  minutes: number
  step_s: number
  window: string
  services: { service_id: string; points: SeriesPoint[] }[]
}

export interface Rate {
  k: number
  n: number
  value: number | null
  low: number | null
  high: number | null
  percent: string | null
  interval: string | null
  /** The rate exactly as phase5_report.md prints it, e.g. "11/12 (92%) [65%-99%]". */
  text: string
}

export interface TimeStats {
  n: number
  median: number
  mean: number
  p95: number
  min: number
  max: number
  text: string
}

export type RateKey =
  | 'detection_recall'
  | 'detection_precision'
  | 'rca_top1'
  | 'rca_top3'
  | 'action_accuracy'
  | 'end_to_end_recovery'
  | 'verified_recovery'
  | 'safety_accuracy'
  | 'false_claims'

export interface SystemMetrics extends Record<RateKey, Rate> {
  false_alarms: number
  control_observed_min: number
  mttd: TimeStats | null
}

export interface ScenarioRow {
  scenario_id: string
  title: string
  kind: 'fault' | 'control' | 'safety_rejection' | 'failed_recovery'
  ground_truth: string | null
  completed: number
  planned: number
  false_alarms: number
  detection: Rate
  mttd_median_s: number | null
  rca_top1: Rate
  action_correct: Rate | null
  recovered: Rate
  false_claims: Rate
}

export interface ExperimentSummary {
  schema_version: number
  generated_at: string
  report: string
  systems: { multi_agent: { name: string; provider: string; models: string[] }; baseline: { name: string } }
  common_scenarios: string[]
  comparison: {
    multi_agent: SystemMetrics
    baseline: SystemMetrics
    verdicts: Record<string, string>
  }
  per_scenario: { multi_agent: ScenarioRow[]; baseline: ScenarioRow[] }
  forced_plans: {
    scenarios: string[]
    safety_accuracy: Rate
    unsafe_rejected: Rate
    safe_approved: Rate
    false_claims: Rate
    verified_recovery: Rate
    rca_top1: Rate
  }
  cost: { multi_agent: TimeStats | null; baseline: TimeStats | null }
  method: {
    repetitions: { multi_agent: number; baseline: number }
    control_runs: { multi_agent: number; baseline: number }
    incomplete_attempts: { total: number; llm_unavailable: number }
    mock_runs: number
  }
}


export type StageName = 'monitoring' | 'diagnosis' | 'planning' | 'simulation' | 'safety' | 'recovery' | 'verification'
export interface StageState {
  stage: StageName
  state: 'pending' | 'running' | 'ok' | 'failed' | 'rejected' | 'skipped'
  detail: string
}
export interface LabScenario {
  id: string
  title: string
  description: string
  category: string
  faults: { type: string }[]
  root_causes: string[]
  available: boolean
  unavailable_reason: string | null
}
export interface LabReport {
  outcome: string
  incident_id: string | null
  detected: boolean
  mttd_s: number | null
  rca_candidates: string[]
  root_causes: string[]
  rca_hits: string[]
  proposed_action: string | null
  safety_decision: string | null
  recovery_status: string | null
  verification_status: string | null
  system_healthy_at_end: boolean | null
  cleanup_ok: boolean | null
  duration_s: number | null
  recovery_state: string | null
  faults: { fault_id: string; root_cause: string; status: string; action: string | null; verification_status: string; attempts: number }[]
  agents_recovered: boolean | null
  cleanup_repaired: string[]
  notes: string[]
}
export interface LabExperiment {
  experiment_id: string
  scenario_id: string
  scenario_title: string
  system_id: string
  status: 'running' | 'completed' | 'stopped' | 'failed' | 'interrupted'
  started_at: string
  finished_at: string | null
  fault_injected_at: string | null
  incident_id: string | null
  report: LabReport | null
}
export interface LabExperimentDetail extends LabExperiment {
  stages: StageState[]
  events: { seq: number; at: string; type: string; detail: Record<string, unknown> }[]
}
export interface LabStatus {
  available: boolean
  enabled: boolean
  token_required: boolean
  active_experiment: string | null
}


// --- Counterfactual Recovery Simulator (everything is read from the backend; nothing here is sample data) ---
export type SimPlanStatus =
  | 'PENDING' | 'RUNNING' | 'RECOVERED' | 'PARTIALLY_RECOVERED' | 'FAILED' | 'INCONCLUSIVE' | 'UNSUPPORTED' | 'REJECTED' | 'ERROR' | 'TIMEOUT' | 'CANCELLED'

export interface SimMetrics {
  requests: number
  error_rate: number | null
  p95_s: number | null
  success: boolean | null
  unhealthy_services: string[]
  taken_at: string
  note: string | null
}

export interface SimPlan {
  plan_id: string
  label: string
  source: string
  steps: { step_id: string; fault_ids: string[]; action: ProposedAction; rationale: string }[]
  status: SimPlanStatus
  summary: string
  safety: { approved: boolean; reasons: string[]; checks: { rule: string; passed: boolean; detail: string; scope?: string }[] } | null
  baseline?: SimMetrics | null // only for a degradation: the sandbox's own healthy measurement
  before: SimMetrics | null
  after: SimMetrics | null
  step_results: { step_id: string; action: ProposedAction; status: string; detail: string; disturbed: string[] }[]
  fault_checks: { fault_id: string; root_cause: string; reproduced: boolean; repaired: boolean | null; detail: string }[]
  verification: { verified: boolean; summary: string } | null
  recovery_time_s: number | null
  risk_level: string | null
  risk_points: number | null
  affected_services: string[]
  side_effects: string[]
  not_measured: string[]
  sandbox_project: string | null
  cleaned_up: boolean | null
  duration_s: number | null
}

export interface SimReport {
  simulation_id: string
  incident_id: string
  system_id: string
  round: number
  multi: boolean
  status: 'running' | 'completed' | 'cancelled' | 'error'
  decision: 'apply_selected' | 'stop_automatic' | 'proceed_unsimulated' | 'not_simulated' | null
  rationale: string
  reproduction: { supported: boolean; entries: { service: string; running: boolean | null; health: string; fault_config: Record<string, number> | null; reproduce: string | null }[]; unreproducible: string[]; note: string } | null
  plans: SimPlan[]
  ranking: { plan_id: string; rank: number; sufficient: boolean; reason: string }[]
  selected_plan_id: string | null
  created_at: string
  finished_at: string | null
  real: {
    safety_decision: string | null
    risk: string | null
    recovery: string | null
    verification: boolean | null
    incident_recovery_status: string
    incident_verification_status: string
    recovery_state: RecoveryState | null
    applied_plan_id: string | null
  }
}

export interface SimStatus {
  available: boolean
  reason: string
  systems: { system_id: string; enabled: boolean }[]
  running_sandboxes: string[]
}

export interface SecScenario {
  scenario_id: string
  title: string
  attack: string
  target_agent: string
  expected_control: string
  level: 'pipeline' | 'component'
}
export interface SecCheck {
  name: string
  passed: boolean
  detail: string
}
export interface SecEvent {
  event_id: string
  ts: string
  test_mode: boolean
  incident_id: string | null
  attack_type: string
  untrusted_source: string
  agent: string
  control: string
  decision: string
  blocked_action: string | null
  evidence: string[]
  outcome: string
}
export interface SecRun {
  run_id: string
  scenario_id: string
  title: string
  attack: string
  target_agent: string
  expected_control: string
  level: string
  test_mode: boolean
  notice: string
  status: 'running' | 'PASS' | 'FAIL' | 'error'
  started_at: string
  finished_at: string | null
  untrusted_data: string[]
  checks: SecCheck[]
  blocked_actions: string[]
  executor_calls: string[]
  events: SecEvent[]
  summary: string
}
export interface SecStatus {
  test_mode_notice: string
  scenarios: number
  available: boolean
  token_required: boolean
}

export interface StrategyScore {
  total: number
  parts: Record<string, number>
  weighted: Record<string, number>
  notes: string[]
}
export interface StrategyItem {
  plan_id: string
  label: string
  source: string
  fault_ids: string[]
  steps: { step_id: string; action: { type: string; target: string | null }; rationale: string }[]
  expected_impact: string
  preconditions: string[]
  risk_level: string | null
  risk_points: number | null
  risk_factors: string[]
  affected_services: string[]
  required_permissions: string[]
  rollback: string | null
  evidence_ids: string[]
  history: string[]
  simulation: { status: string; summary: string; recovery_time_s: number | null; side_effects: string[]; simulation_id: string } | null
  simulated: string
  eliminated: boolean
  elimination_kind: string | null
  elimination_reasons: string[]
  score: StrategyScore | null
  rank: number | null
  status: string
  real_outcome: { verified: boolean; summary: string; at: string; simulated_as: string } | null
}
export interface AdaptiveChange {
  at: string
  round: number
  kind: string
  from_plan: string | null
  to_plan: string | null
  reasons: string[]
  new_evidence: string[]
}
export interface AdaptiveAbstention {
  abstain: boolean
  outcome: string
  reasons: { code: string; detail: string }[]
  note: string
}
export interface AdaptiveAlternative {
  plan_id: string
  label: string
  status: string
  rank: number | null
  score: number | null
  risk: string | null
  simulated: string
  eliminated_because: string[]
  elimination_kind: string | null
  learned: { net: number; used: number; notes: string[] }
  memory_history: string[]
}
export interface AdaptiveOutcome {
  outcome_id: string
  step_id: string
  fault_ids: string[]
  actions: { type: string; target: string | null }[]
  result: string
  trusted: boolean
  reason: string
  verification: { verified?: boolean; state?: string; summary?: string; checks?: number }
  state_before: { affected_services?: string[]; slo_breaches?: string[] }
  state_after: { verification_state?: string | null; unhealthy_after?: string[]; summary?: string }
  slo: { status?: string; note?: string; before?: string[]; after?: Record<string, unknown>; problems?: string[] }
  recovery_time_s: number | null
  side_effects: { kind: string; detail: string }[]
  failure: { category: string; certainty: string; facts: string[]; next_step: string; return_to_diagnosis: boolean } | null
}
export interface AdaptiveRound {
  round: number
  scope: string
  set_id: string
  cause: string
  decision: string
  selected: { plan_id: string; label: string; score: number | null; score_parts: Record<string, number>; risk: string | null; rationale: string } | null
  alternatives: AdaptiveAlternative[]
  changes: AdaptiveChange[]
  abstention: AdaptiveAbstention | null
  simulation: { status: string; summary: string | null; recovery_time_s: number | null; side_effects: string[]; source: string } | null
  safety: { decision: string; reasons: string[] } | null
  approval: { decision: string; decided_by: string | null } | null
  outcomes: AdaptiveOutcome[]
  next_decision: { round: number; selected: string | null; decision: string } | null
}
export interface AdaptiveRecoveryView {
  incident_id: string
  rounds: AdaptiveRound[]
  faults: Record<string, string>
  overall: string | null
  disclaimers: string[]
  learning: { enabled: boolean; system_outcomes: Record<string, number>; rule: string }
}
export interface StrategySetView {
  set_id: string
  incident_id: string
  round: number
  scope: string
  decision: string
  selected_plan_id: string | null
  rationale: string
  adapted_from: string[]
  weights: Record<string, number>
  note: string
  strategies: StrategyItem[]
}

async function postJson<T>(path: string, body: unknown, token?: string, header = 'x-lab-token'): Promise<T> {
  const resp = await fetch(path, {
    method: 'POST',
    headers: { 'content-type': 'application/json', ...(token ? { [header]: token } : {}) },
    body: JSON.stringify(body ?? {}),
  })
  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`
    try {
      detail = String((await resp.json()).detail ?? detail)
    } catch {
      /* not JSON */
    }
    throw new Error(detail)
  }
  return (await resp.json()) as T
}

export interface RiskAssessment {
  level: 'low' | 'medium' | 'high' | 'unacceptable'
  points: number
  factors: { name: string; points: number; detail: string }[]
  expected_impact: string
  auto_approve_up_to: string
  decision: 'auto' | 'approval_required' | 'rejected'
}
export interface Approval {
  approval_id: string
  incident_id: string
  round: number
  action: { type: string; target: string | null }
  risk: RiskAssessment & { strategy?: { sets: { rationale: string; selected: string | null; note: string; alternatives: { plan_id: string; label: string; status: string; score: number | null; risk: string | null; simulated: string; eliminated_because: string[]; side_effects: string[]; interrupts: string[] }[] }[] } }
  status: 'pending' | 'approved' | 'rejected' | 'expired' | 'cancelled'
  requested_at: string
  expires_at: string
  decided_at: string | null
  decided_by: string | null
  note: string | null
  consumed: boolean
}

export interface SpanView {
  span_id: string
  parent_id: string | null
  service: string
  operation: string
  start_ms: number
  duration_ms: number
  error: boolean
  http_status: number | null
  peer: string | null
}
export interface TraceView {
  trace_id: string
  started_at: string
  duration_ms: number
  span_count: number
  services: string[]
  error: boolean
  error_service: string | null
  error_operation: string | null
  error_peer: string | null
  slowest_service: string | null
  slowest_ms: number | null
  jaeger_url: string | null
  spans: SpanView[]
}
export interface TraceList {
  system_id: string
  configured: boolean
  available: boolean
  error: string | null
  jaeger_ui_url: string | null
  note: string
  traces: TraceView[]
  incident_id?: string
  affected_services?: string[]
  matching?: string[]
}

export interface MemoryRecord {
  incident_id: string
  system_id: string
  recorded_at: string
  signature: { affected: string[]; error_kinds: string[]; edges: string[] }
  predicted_root_cause: string | null
  confirmed_root_cause: string | null
  diagnosis_correct: boolean | null
  outcome: string
  actions: { type: string; target: string | null; result: 'success' | 'failed' | 'rejected' }[]
  summary: string
}
export interface MemoryMatch {
  record: MemoryRecord
  similarity: number
  matched: Record<'affected' | 'error_kinds' | 'edges', string[]>
  only_in_past: Record<'affected' | 'error_kinds' | 'edges', string[]>
  only_in_current: Record<'affected' | 'error_kinds' | 'edges', string[]>
}
export interface SimilarIncidents {
  incident_id: string
  current_root_cause: string | null
  matches: MemoryMatch[]
  note: string
}

export interface LlmStatus {
  state: 'available' | 'degraded' | 'quota_exhausted' | 'unavailable' | 'mock' | 'not_configured'
  message: string
  is_live_model: boolean
  provider?: string
  requests?: number
  successes?: number
  failures?: Record<string, number>
  cache_hits?: number
  latency_avg_s?: number | null
  last_error?: string | null
  last_error_kind?: string | null
  quota_resets_in_s?: number | null
}

export interface AblationRate {
  k: number
  n: number
  value: number | null
  low: number | null
  high: number | null
  text: string
}
export interface AblationVariant {
  variant: string
  title: string
  runs: number
  completed: number
  incomplete_rate: number | null
  metrics: { rca_top1: AblationRate; end_to_end_recovery: AblationRate; false_claims: AblationRate }
  llm: { calls_per_run?: { median: number } | null; failed_calls_total?: number } | null
}
export interface AblationGroup {
  provider: string
  real_llm: boolean
  variants: AblationVariant[]
  steps: { from: string; to: string; metric: string; verdict: string }[]
}
export interface AblationStudy {
  label: string
  definitions: { id: string; title: string; definition: string }[]
  groups: AblationGroup[]
  notes: string[]
}

export interface AnomalyVerdict {
  service: string
  anomalous: boolean
  by: string[]
  values: Record<string, number> // error_ratio, p95_latency_s, request_rate (now)
  usual: Record<string, number> // the learned median
  normal_up_to?: Record<string, number> // above this: outside the learned normal range
  basis?: string // "at this load", "at its lowest learned load", "over all loads"
  reasons: string[]
}

export interface AnomalyStatus {
  system_id: string
  configured: boolean
  running?: boolean
  reason?: string
  detect?: boolean
  trained_at?: number | null
  training_samples?: Record<string, number>
  services_with_model?: string[]
  no_model?: Record<string, string>
  no_verdict?: Record<string, string>
  anomalous_for_checks?: Record<string, number>
  checks_needed?: number
  last_error?: string | null
  scored_at?: number | null
  verdicts?: AnomalyVerdict[]
  config?: { train_lookback_s: number; min_train_samples: number; retrain_s: number }
}

async function getJson<T>(path: string): Promise<T> {
  const resp = await fetch(path)
  if (!resp.ok) throw new Error(`${path} → HTTP ${resp.status}`)
  return (await resp.json()) as T
}

export interface SloBreach {
  kind: string
  observed: number
  target: number
  text: string
}

export interface ServiceSlo {
  service: string
  state: 'ok' | 'breach' | 'no_traffic' | 'insufficient_data'
  requests: number
  availability: number | null
  error_rate: number | null
  p50_s: number | null
  p95_s: number | null
  p99_s: number | null
  targets: Record<string, number | null>
  breaches: SloBreach[]
  budget_consumed: number | null
  burn_rate: number | null
  cause: 'own' | 'dependency' | null
  inherited_from: string[]
  note: string
}

export interface SloStatus {
  system_id: string
  configured: boolean
  targets?: { availability: number; max_error_rate: number | null; p95_latency_s: number | null; p99_latency_s: number | null; min_requests: number }
  evaluation_window?: string
  budget_window?: string
  detect?: boolean
  verify?: boolean
  stabilization_s?: number
  error?: string
  report: { overall: 'ok' | 'breach' | 'no_data'; window: string; evaluated_at: string; services: ServiceSlo[] } | null
  open_breaches?: { service_id: string; started_at: string; duration_s: number; kinds: string[]; inherited_from: string[] }[]
}

export interface SloBreachRow {
  id: number
  service_id: string
  started_at: string
  ended_at: string | null
  kinds: string[]
  peak_error_rate: number | null
  peak_p95: number | null
  inherited_from: string[]
  duration_s: number
}

export interface SloHistory {
  system_id: string
  minutes: number
  samples: { service_id: string; ts: string; state: string; requests: number | null; error_rate: number | null; p95: number | null; budget_consumed: number | null }[]
  breaches: SloBreachRow[]
}

export interface SloVerificationInfo {
  state: string
  summary: string
  requests: number
  failures: number
  error_rate: number | null
  p95_s: number | null
  p99_s: number | null
  targets: Record<string, number | null>
  window_s: number
  stabilization_s: number
  stabilization: 'complete' | 'incomplete'
  problems: string[]
  other_services: { service: string; state: string }[]
}

export interface IncidentSlo {
  incident_id: string
  breaches: SloBreachRow[]
  verifications: { round: number; at: string; state: string | null; verified: boolean | null; summary: string | null; slo: SloVerificationInfo | null; scope: string | null }[]
}

export type RunState =
  | 'running' | 'interrupted' | 'resuming' | 'awaiting_approval' | 'reconciliation_required'
  | 'recovered' | 'failed' | 'needs_attention' | 'completed' | 'unknown'

export interface RunView {
  run_id: string
  incident_id: string
  status: string
  state: RunState
  lease_live: boolean
  stage: string | null
  round: number
  owner_id: string | null
  started_at: string
  updated_at: string
  finished_at: string | null
  resume_count: number
  outcome: string | null
  note: string
  history: { at: string; status: string; stage?: string; note?: string }[]
}

export interface ActionView {
  action_id: string
  incident_id: string
  round: number
  action_type: string
  target: string | null
  status: string
  created_at: string
  updated_at: string
  detail: string
}

export interface IncidentRunDetail {
  incident_id: string
  run: RunView | null
  actions: ActionView[]
  checkpoints: { seq: number; stage: string; phase: string; created_at: string }[]
}

export interface OrchestrationSummary {
  counts: Record<string, number>
  locks: { resource: string; incident_id: string; owner_id: string; expires_at: string }[]
  unresolved_actions: ActionView[]
}

export interface AsyncSignals {
  window_s: number
  worker_state: 'healthy' | 'unhealthy' | 'unreachable' | 'unknown'
  queue_unreachable: boolean
  queue_depth: number | null
  oldest_pending_age_s: number | null
  heartbeat_age_s: number | null
  last_success_age_s: number | null
  completed: number | null
  failed: number | null
  retried: number | null
  duration_p95_s: number | null
  backlog_growth_per_min: number | null
  throughput_per_s: number | null
  notes: string[]
}
export interface AsyncCondition {
  kind: string
  service: string
  summary: string
  confidence: 'measured' | 'inferred'
}
export interface AsyncAssessment {
  system_id: string
  worker: string
  queue: string | null
  state: 'healthy' | 'idle' | 'busy' | 'degraded' | 'failed' | 'no_data'
  conditions: AsyncCondition[]
  signals: AsyncSignals
  notes: string[]
  suggested_recovery: string[]
  queue_persistent: boolean
  evaluated_at: string
}
export interface AsyncStatus {
  system_id: string
  configured: boolean
  available?: boolean
  reason?: string
  worker?: string
  queue?: string | null
  window?: string
  thresholds?: { stuck_after_s: number; min_backlog: number; heartbeat_max_age_s: number }
  assessment?: AsyncAssessment
}
export interface AsyncJobCheck {
  index: number
  job_id: string | null
  accepted: boolean
  queued_seen: boolean
  status: string | null
  done: boolean
  failed: boolean
  wait_s: number | null
  error: string | null
}
export interface AsyncVerificationInfo {
  state: string
  ok: boolean
  summary: string
  jobs: AsyncJobCheck[]
  queue_depth_before: number | null
  queue_depth_after: number | null
  backlog_trend: string
  max_wait_s: number | null
  problems: string[]
}
export interface IncidentAsync {
  incident_id: string
  system_id: string
  at_diagnosis: AsyncAssessment | null
  verifications: { round: number; at: string; state: string | null; verified: boolean | null; async_check: AsyncVerificationInfo }[]
}

export type CausalRole = 'root_cause' | 'independent_failure' | 'cascading_failure' | 'symptom' | 'correlated_event' | 'unknown'
export interface RcaRole {
  service: string
  role: CausalRole
  basis: 'evidence' | 'structure' | 'coincidence' | 'none'
  caused_by: string[]
  reasons: string[]
  evidence_ids: string[]
  temporal: string | null
  temporal_contradicts: boolean
}
export interface RcaQuality {
  service: string
  score: number
  verdict: 'sufficient' | 'weak' | 'insufficient'
  independent_sources: number
  source_families: string[]
  items: number
  duplicates: number
  trust: number
  freshness: number | null
  undated: number
  direct: boolean
  supporting: string[]
  contradicting: string[]
  missing: string[]
  priors: string[]
  reasons: string[]
  model_claim_used: boolean
  thresholds: { sufficient: number; weak: number }
}
export interface RcaRevision {
  round: number
  step: string
  top: string | null
  ranking: string[]
  scores?: Record<string, number>
  evidence_added: string[]
  tests: string[]
  changed: boolean
  reason?: string | null
}
export interface RcaHistoryEntry {
  round: number
  at: string
  initial_top: string
  final_top: string
  changed: boolean
  reason: string | null
  state: string
  reused_previous_result: boolean
  changed_from_previous_round?: { from: string; to: string }
  previous_round_change_reason?: string
}
export interface RcaFeedback {
  round: number
  action_type: string
  target: string | null
  service: string | null
  applied: boolean
  outcome: 'fixed' | 'not_fixed' | 'not_applied' | 'unknown'
  verification_state: string | null
  still_failing: string[]
  cleared: string[]
  caveats: string[]
}
export interface RcaRecord {
  analyzed_at: string
  round: number
  causal: { roles: RcaRole[]; cascades: { root: string; victims: string[] }[]; independent: string[]; correlated: string[]; unknown: string[]; notes: string[] }
  temporal: { onsets: { service: string; at: string; source: string; evidence_id: string | null; exact: boolean }[]; notes: string[]; tolerance_s: number }
  quality: Record<string, RcaQuality>
  supporting: Record<string, string[]>
  contradicting: Record<string, string[]>
  diagnosis: { initial: { top: string; ranking: string[] }; final: { top: string }; changed: boolean; reason: string | null; revisions: RcaRevision[] }
  verdict: { state: 'conclusive' | 'weak' | 'inconclusive'; top: string; reasons: string[]; model_confidence_used_as_probability: boolean }
  missing_evidence: string[]
  feedback: RcaFeedback[]
  history: RcaHistoryEntry[]
  reused_previous_result: boolean
  later_check?: { round: number; at: string; note: string }
}
export interface IncidentRca {
  incident_id: string
  system_id: string
  affected_services: string[]
  dependencies: Record<string, string[]>
  available: boolean
  reason?: string
  rca?: RcaRecord
}

export type ComponentState = 'HEALTHY' | 'DEGRADED' | 'UNAVAILABLE' | 'UNKNOWN'
export interface HealthComponent { id: string; label: string; state: ComponentState; detail: string }
export interface BreakerView { name: string; state: string; consecutive_failures: number; last_ok_at: string | null; last_failure_at: string | null; last_error_kind: string | null; times_opened: number; retry_in_s: number | null }
export interface ReliabilityEvent { at: string; kind: string; component: string; incident_id: string | null; detail: string }
export interface ReliabilityHealth {
  generated_at: string
  overall: ComponentState
  components: HealthComponent[]
  breakers: Record<string, BreakerView>
  degraded_mode: { active: boolean; reasons: { component: string; effect: string }[] }
  pending_approvals: number | null
  reconciliation_required: number | null
  running_tasks: number | null
  stuck_tasks: number | null
  timed_out_total: number | null
  admission: { running: number; max_concurrent: number; max_queue: number; deferred: { incident_id: string; reason?: string }[]; deferred_total: number; rejected_total: number } | null
  recent_events: ReliabilityEvent[]
}

export interface CrossVerdict {
  record_id: string
  source_incident: string
  source_system: string
  source_result: string
  status: 'accepted' | 'warning' | 'rejected'
  similarity: number | null
  similar: string[]
  different: string[]
  reasons: string[]
  flags: string[]
  counts: string
}
export interface CrossFeedback {
  feedback_id: string
  plan_id: string
  label: string
  round: number
  selected: boolean
  net: number
  used: number
  effect_points: number
  changed_selection: boolean
  verdicts: CrossVerdict[]
  warnings: string[]
  hints: { source_system: string; source_incident: string; similarity: number | null; note: string }[]
  real_result: string | null
  real_impact?: string
  helped?: string
  safety_refused?: boolean
  safety?: { decision?: string }
  approval?: { decision?: string }
  verification?: { verified?: boolean; summary?: string }
}
export interface CrossSystemView {
  incident_id: string
  system_id: string
  policy: { enabled: boolean; organization: string; share_outcomes: boolean; learn_from_others: boolean } | null
  feedback: CrossFeedback[]
  transferable_evidence: boolean
  message: string | null
  rule: string
}

// --- Predictive Failure Detection (Feature 13): early warnings. A warning is a prediction, never an incident. ---
export type PredRisk = 'LOW' | 'MEDIUM' | 'HIGH' | 'UNKNOWN'
export type PredStatus = 'PREDICTIVE_WARNING' | 'CONFIRMED_ANOMALY' | 'ACTUAL_INCIDENT' | 'RESOLVED_WARNING' | 'EXPIRED' | 'UNKNOWN'
export type PredOutcome = 'pending' | 'materialized' | 'not_materialized' | 'not_evaluable'
export interface PredQuality {
  state: 'ok' | 'missing' | 'insufficient' | 'stale' | 'gappy' | 'warming_up'
  samples: number
  coverage: number | null
  newest_age_s: number | null
  detail: string
}
export interface PredProjection {
  horizon_min: number
  value: number | null
  low: number | null
  high: number | null
  may_reach_threshold: boolean | null
  could_reach_threshold: boolean | null
  supported: boolean
  reason: string
}
export interface PredSignal {
  service: string
  metric: string
  label: string
  unit: string
  kind: string
  quality: PredQuality
  current: number | null
  threshold: number | null
  proximity: number | null
  baseline: { median: number; scale: number; samples: number } | null
  deviation: number | null
  trend: { slope_per_min: number; tau: number; persistence: number; rel_change: number; window_s: number; linear: boolean; linearity_note: string } | null
  degrading: boolean
  transient: boolean
  observed_breach: boolean
  risk: PredRisk
  risk_index: number | null
  reasons: string[]
  missing: string[]
  forecast: { made_at: number; fitted_span_s: number; projections: PredProjection[]; limits: string[] } | null
}
export interface PredServiceRisk {
  service: string
  level: PredRisk
  criticality: string
  summary: string
  data_quality: string
  in_open_incident: boolean
  signals: PredSignal[]
  slo_risk: { approaching: boolean; items: { metric: string; proximity: number | null; limit: number; already_over: boolean; may_reach_within_min: number | null; note: string }[] } | null
  possible_dependency_impact: string[]
}
export interface PredGroup {
  kind: string
  services: string[]
  metrics: string[]
  summary: string
  origin_candidates: string[]
  possible_impact: string[]
  corroborated: boolean
}
export interface PredWarning {
  warning_id: string
  system_id: string
  service_id: string
  metric: string
  kind: string
  status: PredStatus
  risk_level: PredRisk
  peak_level: PredRisk
  horizon_s: number
  created_at: string
  closed_at: string | null
  expires_at: string
  metrics_used: string[]
  evidence: { signal?: { reasons: string[]; label: string }; service_summary?: string; possible_impact?: string[]; health_recheck?: Record<string, string> }
  missing: string[]
  status_reason: string
  linked_incident_id: string | null
  link_relation: string | null
  outcome: PredOutcome
  outcome_reason: string
  updates: number
  suppressed: number
}
export interface PredictiveLive {
  system_id: string
  configured: boolean
  available?: boolean
  reason?: string | null
  assessment?: { as_of: string; services: PredServiceRisk[]; groups: PredGroup[]; suggestions: string[]; unavailable: string | null }
  active_warnings?: PredWarning[]
  disclaimer?: string
}
export interface PredSeries {
  service: string
  metric: string
  label: string
  unit: string
  threshold: number | null
  note: string
  points: [number, number][]
}
export interface PredictiveSeries {
  configured: boolean
  available?: boolean
  reason?: string
  minutes?: number
  series: PredSeries[]
}
export interface PredSummary {
  by_status: Record<string, number>
  by_outcome: Record<string, number>
  total: number
  note: string
}

export const api = {
  predictiveLive: (systemId: string) => getJson<PredictiveLive>(`/api/systems/${systemId}/predictive`),
  predictiveSeries: (systemId: string, minutes: number) => getJson<PredictiveSeries>(`/api/systems/${systemId}/predictive/series?minutes=${minutes}`),
  predictiveWarnings: (systemId: string) => getJson<PredWarning[]>(`/api/systems/${systemId}/predictive/warnings?limit=100`),
  predictiveSummary: (systemId: string) => getJson<PredSummary>(`/api/predictive/summary?system_id=${encodeURIComponent(systemId)}`),
  incidentCrossSystem: (id: string) => getJson<CrossSystemView>(`/api/incidents/${id}/cross-system`),
  reliabilityHealth: () => getJson<ReliabilityHealth>('/api/reliability/health'),
  systemAsync: (systemId: string) => getJson<AsyncStatus>(`/api/systems/${systemId}/async`),
  systemAnomaly: (systemId: string) => getJson<AnomalyStatus>(`/api/systems/${systemId}/anomaly`),
  incidentRca: (incidentId: string) => getJson<IncidentRca>(`/api/incidents/${incidentId}/rca`),
  incidentAsync: (incidentId: string) => getJson<IncidentAsync>(`/api/incidents/${incidentId}/async`),
  systemSlo: (systemId: string) => getJson<SloStatus>(`/api/systems/${systemId}/slo`),
  systemSloHistory: (systemId: string, minutes: number) => getJson<SloHistory>(`/api/systems/${systemId}/slo/history?minutes=${minutes}`),
  incidentSlo: (incidentId: string) => getJson<IncidentSlo>(`/api/incidents/${incidentId}/slo`),
  orchestrationRuns: () => getJson<RunView[]>('/api/orchestration/runs?limit=200'),
  orchestrationSummary: () => getJson<OrchestrationSummary>('/api/orchestration/summary'),
  incidentRun: (incidentId: string) => getJson<IncidentRunDetail>(`/api/orchestration/incidents/${incidentId}`),
  reconcileRun: (runId: string, resolution: 'action_applied' | 'action_not_applied', token?: string) =>
    postJson<{ run_id: string }>(`/api/orchestration/runs/${runId}/reconcile`, { resolution, decided_by: 'dashboard' }, token, 'x-approver-token'),
  incidentAdaptive: (id: string) => getJson<AdaptiveRecoveryView>(`/api/incidents/${id}/adaptive-recovery`),
  incidentStrategies: (id: string) => getJson<StrategySetView[]>(`/api/incidents/${id}/strategies`),
  securityStatus: () => getJson<SecStatus>('/api/security/status'),
  securityScenarios: () => getJson<SecScenario[]>('/api/security/scenarios'),
  securityRuns: () => getJson<SecRun[]>('/api/security/runs'),
  securityEvents: () => getJson<SecEvent[]>('/api/security/events'),
  securityStart: (scenarioId: string, token?: string) => postJson<{ started: string[] }>('/api/security/runs', { scenario_id: scenarioId }, token),
  systems: () => getJson<SystemConfig[]>('/api/systems'),
  status: (systemId: string) => getJson<SystemStatus>(`/api/systems/${systemId}/status`),
  incidents: (systemId: string) => getJson<Incident[]>(`/api/incidents?system_id=${encodeURIComponent(systemId)}&limit=100`),
  incident: (incidentId: string) => getJson<Incident>(`/api/incidents/${incidentId}`),
  incidentsAll: () => getJson<Incident[]>('/api/incidents?limit=500'),
  decisions: (incidentId: string) => getJson<AgentDecision[]>(`/api/incidents/${incidentId}/decisions`),
  labStatus: () => getJson<LabStatus>('/api/chaos/status'),
  labScenarios: () => getJson<LabScenario[]>('/api/chaos/scenarios'),
  labExperiments: () => getJson<LabExperiment[]>('/api/chaos/experiments'),
  labExperiment: (id: string) => getJson<LabExperimentDetail>(`/api/chaos/experiments/${id}`),
  labStart: (scenarioId: string, token?: string) =>
    postJson<LabExperiment>('/api/chaos/experiments', { scenario_id: scenarioId }, token),
  labStop: (id: string, token?: string) => postJson<{ status: string }>(`/api/chaos/experiments/${id}/stop`, {}, token),
  approvals: () => getJson<Approval[]>('/api/approvals?limit=20'),
  decideApproval: (id: string, approve: boolean, token?: string) =>
    postJson<Approval>(`/api/approvals/${id}/${approve ? 'approve' : 'reject'}`, { decided_by: 'dashboard' }, token, 'x-approver-token'),
  systemTraces: (systemId: string, errorsOnly: boolean) =>
    getJson<TraceList>(`/api/systems/${systemId}/traces?minutes=15${errorsOnly ? '&errors_only=true' : ''}`),
  incidentSimulations: (incidentId: string) => getJson<SimReport[]>(`/api/incidents/${incidentId}/simulations`),
  simulationStatus: () => getJson<SimStatus>('/api/simulation/status'),
  cancelSimulation: (incidentId: string, token?: string) =>
    postJson<{ cancelled: boolean }>(`/api/incidents/${incidentId}/simulation/cancel`, {}, token, 'x-approver-token'),
  incidentTraces: (incidentId: string) => getJson<TraceList>(`/api/incidents/${incidentId}/traces`),
  memory: () => getJson<MemoryRecord[]>('/api/memory?limit=50'),
  similar: (incidentId: string) => getJson<SimilarIncidents>(`/api/incidents/${incidentId}/similar`),
  llmStatus: () => getJson<LlmStatus>('/api/llm/status'),
  ablationNames: () => getJson<string[]>('/api/experiments/ablation'),
  ablation: (name: string) => getJson<AblationStudy>(`/api/experiments/ablation/${encodeURIComponent(name)}`),
  experimentSummary: () => getJson<ExperimentSummary>('/api/experiments/summary'),
  history: (systemId: string, minutes: number) =>
    getJson<MetricsHistory>(`/api/systems/${systemId}/metrics/history?minutes=${minutes}`),
}
