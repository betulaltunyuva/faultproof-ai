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
  experimentSummary: () => getJson<ExperimentSummary>('/api/experiments/summary'),
  history: (systemId: string, minutes: number) =>
    getJson<MetricsHistory>(`/api/systems/${systemId}/metrics/history?minutes=${minutes}`),
}
