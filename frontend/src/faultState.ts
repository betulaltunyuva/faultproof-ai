import type { Incident, RecoveryState } from './api'
import type { Tone } from './format'

export const RECOVERY_STATE: Record<RecoveryState, { label: string; tone: Tone }> = {
  FULLY_RECOVERED: { label: 'Fully recovered', tone: 'ok' },
  PARTIALLY_RECOVERED: { label: 'Partially recovered', tone: 'warn' },
  FAILED: { label: 'Failed', tone: 'bad' },
  NEEDS_ATTENTION: { label: 'Needs attention', tone: 'warn' },
  INCONCLUSIVE: { label: 'Inconclusive', tone: 'mute' },
}

/** Active (not yet verified-recovered) faults of an incident. */
export const activeFaults = (incident: Incident) => incident.faults.filter((f) => f.status !== 'recovered')

