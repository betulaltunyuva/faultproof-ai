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
  type: 'restart' | 'rollback_config' | 'no_action'
  target: string | null
}

export interface Incident {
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


export type StageName = 'monitoring' | 'diagnosis' | 'planning' | 'safety' | 'recovery' | 'verification'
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
  risk: RiskAssessment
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

async function getJson<T>(path: string): Promise<T> {
  const resp = await fetch(path)
  if (!resp.ok) throw new Error(`${path} → HTTP ${resp.status}`)
  return (await resp.json()) as T
}

export const api = {
  systems: () => getJson<SystemConfig[]>('/api/systems'),
  status: (systemId: string) => getJson<SystemStatus>(`/api/systems/${systemId}/status`),
  incidents: (systemId: string) => getJson<Incident[]>(`/api/incidents?system_id=${encodeURIComponent(systemId)}&limit=100`),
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
