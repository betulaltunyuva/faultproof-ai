import type { HealthState, SystemStatus } from './api'

export const HEALTH: Record<HealthState, { label: string; dot: string; text: string; border: string }> = {
  healthy: { label: 'Healthy', dot: 'bg-emerald-400', text: 'text-emerald-300', border: 'border-emerald-500/50' },
  unhealthy: { label: 'Unhealthy', dot: 'bg-red-400', text: 'text-red-300', border: 'border-red-500/70' },
  unreachable: { label: 'Unreachable', dot: 'bg-rose-500', text: 'text-rose-300', border: 'border-rose-600/70' },
  unknown: { label: 'Observed via dependants', dot: 'bg-slate-400', text: 'text-slate-300', border: 'border-slate-600' },
}

/** A system is healthy when no service is failing and its end-to-end transaction passes. */
export function systemHealthy(status: SystemStatus): boolean {
  return status.verification_ok !== false && status.services.every((s) => s.state === 'healthy' || s.state === 'unknown')
}
