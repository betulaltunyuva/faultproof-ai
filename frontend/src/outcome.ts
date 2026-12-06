import type { AgentDecision, Incident } from './api'
import type { Tone } from './format'

const str = (v: unknown): string => (typeof v === 'string' ? v : v == null ? '' : String(v))

export const RESULT_LABEL: Record<string, { label: string; tone: Tone }> = {
  recovered: { label: 'Recovered and verified', tone: 'ok' },
  completed: { label: 'Analysis completed (no recovery executed)', tone: 'info' },
  stopped_by_safety: { label: 'Stopped by the Safety Agent', tone: 'warn' },
  partially_recovered: { label: 'Partially recovered: some faults remain', tone: 'warn' },
  needs_attention: { label: 'Needs attention: no safe automatic action', tone: 'warn' },
  inconclusive: { label: 'Inconclusive: not enough evidence to verify', tone: 'mute' },
  approval_denied: { label: 'Recovery not approved by a human', tone: 'warn' },
  approval_expired: { label: 'Approval request expired (nothing ran)', tone: 'warn' },
  recovery_failed: { label: 'Recovery failed', tone: 'bad' },
  verification_failed: { label: 'Verification failed', tone: 'bad' },
  slo_degraded: { label: 'SLO degraded: the system answers but still misses its objectives', tone: 'warn' },
  failed: { label: 'Analysis failed', tone: 'bad' },
  reconciliation_required: { label: 'Reconciliation required: a recovery action has an unknown outcome (nothing was repeated)', tone: 'bad' },
  resume_exhausted: { label: 'Interrupted too many times: a person has to look', tone: 'bad' },
}

export function outcomeOf(decisions: AgentDecision[] | null, incident: Incident): { label: string; tone: Tone } {
  const final = decisions?.filter((d) => d.agent === 'orchestrator').at(-1)
  const result = final ? str(final.output.result) : ''
  if (result && RESULT_LABEL[result]) return RESULT_LABEL[result]
  if (incident.verification_status === 'passed') return RESULT_LABEL.recovered
  if (incident.safety_decision === 'rejected') return RESULT_LABEL.stopped_by_safety
  if (incident.verification_status === 'failed') return RESULT_LABEL.verification_failed
  if (incident.recovery_status === 'failed') return RESULT_LABEL.recovery_failed
  return { label: incident.status === 'open' ? 'In progress' : 'Resolved', tone: incident.status === 'open' ? 'info' : 'mute' }
}
