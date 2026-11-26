export type HealthState = 'healthy' | 'unhealthy' | 'unreachable' | 'unknown'

export interface ServiceConfig {
  id: string
  kind: 'http' | 'datastore' | 'worker'
  container: string | null
  dependencies: string[]
  allowed_actions: string[]
}

export interface SystemConfig {
  system_id: string
  name: string
  description: string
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
}

async function getJson<T>(path: string): Promise<T> {
  const resp = await fetch(path)
  if (!resp.ok) throw new Error(`${path} → HTTP ${resp.status}`)
  return (await resp.json()) as T
}

export const api = {
  systems: () => getJson<SystemConfig[]>('/api/systems'),
  status: (systemId: string) => getJson<SystemStatus>(`/api/systems/${systemId}/status`),
}
