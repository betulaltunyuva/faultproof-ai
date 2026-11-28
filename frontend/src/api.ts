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
  history: (systemId: string, minutes: number) =>
    getJson<MetricsHistory>(`/api/systems/${systemId}/metrics/history?minutes=${minutes}`),
}
