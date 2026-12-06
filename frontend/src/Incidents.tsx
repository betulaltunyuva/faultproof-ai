import { Siren } from 'lucide-react'
import { api, type Incident, type RunView } from './api'
import IncidentStory from './IncidentStory'
import { RunBadge } from './Orchestration'
import { fmtDateTime, type Tone } from './format'
import { outcomeOf } from './outcome'
import { Badge, Card, Empty, ErrorNote, SkeletonCard } from './ui'
import { TONE_TEXT, TONE_PANEL } from './tones'
import { usePoll } from './usePoll'

const POLL_MS = 3000

/** Quick colour for a stage value stored on the incident (safety_decision, recovery_status, ...). */
function stageTone(value: string): Tone {
  if (['approved', 'executed', 'passed'].includes(value)) return 'ok'
  if (['rejected', 'failed'].includes(value)) return 'bad'
  if (value === 'in_progress') return 'info'
  return 'mute'
}

function IncidentRow({ incident, selected, onSelect, run }: { incident: Incident; selected: boolean; onSelect: () => void; run?: RunView }) {
  const problem = incident.safety_decision === 'rejected' || incident.verification_status === 'failed' || incident.recovery_status === 'failed'
  return (
    <button
      onClick={onSelect}
      className={`w-full rounded-lg border px-3 py-2 text-left transition ${
        selected ? 'border-sky-500 bg-sky-500/10' : problem ? 'border-red-500/40 bg-red-950/20 hover:border-red-400' : 'border-slate-800 bg-slate-900 hover:border-slate-600'
      }`}
    >
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
        <span className="whitespace-nowrap font-mono text-sm font-semibold text-slate-100">{incident.incident_id}</span>
        <Badge tone={incident.status === 'open' ? 'warn' : 'ok'}>{incident.status}</Badge>
        {problem && <Badge tone="bad">problem</Badge>}
        <RunBadge run={run} />
        <span className="ml-auto text-xs text-slate-500">{fmtDateTime(incident.detected_at)}</span>
      </div>
      <div className="mt-1 truncate text-xs text-slate-400">affected: {incident.affected_services.join(', ') || '—'}</div>
    </button>
  )
}

function Detail({ incident }: { incident: Incident }) {
  const { data: decisions, error } = usePoll(() => api.decisions(incident.incident_id), POLL_MS, incident.incident_id, { live: true })
  const { data: simulations } = usePoll(() => api.incidentSimulations(incident.incident_id), POLL_MS, `sim-${incident.incident_id}`, { live: true })
  const outcome = outcomeOf(decisions, incident)
  return (
    <div className="min-w-0 space-y-4">
      <div className={`rounded-lg border px-3 py-2 ${TONE_PANEL[outcome.tone]}`}>
        <div className="text-xs uppercase tracking-wide text-slate-400">{incident.incident_id} · outcome</div>
        <div className={`text-base font-semibold ${TONE_TEXT[outcome.tone]}`}>{outcome.label}</div>
        <div className="mt-2 flex flex-wrap gap-2 text-xs">
          <Badge tone={stageTone(incident.safety_decision)}>safety: {incident.safety_decision}</Badge>
          <Badge tone={stageTone(incident.recovery_status)}>recovery: {incident.recovery_status}</Badge>
          <Badge tone={stageTone(incident.verification_status)}>verification: {incident.verification_status}</Badge>
          {incident.resolved_at && <Badge>resolved {fmtDateTime(incident.resolved_at)}</Badge>}
        </div>
      </div>
      {error && <ErrorNote>Could not load agent decisions: {error}</ErrorNote>}
      {incident.state_reconciled && <p className="text-xs text-slate-400">Shown state reconciled with the recorded verification: {incident.state_reconciled}</p>}
      {decisions ? <IncidentStory incident={incident} decisions={decisions} simulations={simulations} /> : !error && <SkeletonCard lines={5} />}
    </div>
  )
}

export default function Incidents({ incidents, selectedId, onSelect }: { incidents: Incident[]; selectedId?: string | null; onSelect?: (id: string) => void }) {
  const { data: runs } = usePoll(api.orchestrationRuns, POLL_MS, 'orch-runs', { live: true })
  const selected = incidents.find((i) => i.incident_id === selectedId) ?? incidents[0] ?? null

  return (
    <Card title="Incidents" icon={Siren} right={<span className="text-xs text-slate-500">{incidents.length} total</span>}>
      {incidents.length === 0 ? (
        <Empty icon={Siren} title="No incidents recorded for this system yet">The agents are watching. Start a fault in the Chaos Lab and the story appears here.</Empty>
      ) : (
        <div className="grid gap-4 lg:grid-cols-[300px_1fr]">
          <div className="max-h-[70vh] space-y-2 overflow-y-auto pr-1">
            {incidents.map((i) => (
              <IncidentRow key={i.incident_id} incident={i} selected={i.incident_id === selected?.incident_id} onSelect={() => onSelect?.(i.incident_id)} run={runs?.find((r) => r.incident_id === i.incident_id)} />
            ))}
          </div>
          {selected && <Detail key={selected.incident_id} incident={selected} />}
        </div>
      )}
    </Card>
  )
}
