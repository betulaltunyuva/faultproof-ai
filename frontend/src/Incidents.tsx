import { useState } from 'react'
import { api, type Incident, type RunView } from './api'
import { RunBadge, RunCard } from './Orchestration'
import { fmtDateTime, type Tone } from './format'
import Faults from './Faults'
import { SimilarIncidentsCard } from './Memory'
import Simulation from './Simulation'
import AsyncRecovery from './AsyncRecovery'
import RcaPanel from './RcaPanel'
import SloRecovery from './SloRecovery'
import AdaptiveRecovery from './AdaptiveRecovery'
import CrossSystem from './CrossSystem'
import Strategy from './Strategy'
import Timeline from './Timeline'
import Traces from './Traces'
import { outcomeOf } from './outcome'
import { Badge, Card } from './ui'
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
  const { data: decisions, error } = usePoll(() => api.decisions(incident.incident_id), POLL_MS, incident.incident_id)
  const outcome = outcomeOf(decisions, incident)
  const banner: Record<Tone, string> = {
    ok: 'border-emerald-500/40 bg-emerald-500/10 text-emerald-200',
    bad: 'border-red-500/60 bg-red-500/15 text-red-200',
    warn: 'border-amber-500/50 bg-amber-500/10 text-amber-200',
    info: 'border-sky-500/40 bg-sky-500/10 text-sky-200',
    mute: 'border-slate-700 bg-slate-800/50 text-slate-300',
  }
  return (
    <div className="space-y-4">
      <div className={`rounded-lg border px-3 py-2 ${banner[outcome.tone]}`}>
        <div className="text-xs uppercase tracking-wide opacity-70">{incident.incident_id} · outcome</div>
        <div className="text-base font-semibold">{outcome.label}</div>
      </div>
      <div className="flex flex-wrap gap-2 text-xs">
        <Badge tone={stageTone(incident.safety_decision)}>safety: {incident.safety_decision}</Badge>
        <Badge tone={stageTone(incident.recovery_status)}>recovery: {incident.recovery_status}</Badge>
        <Badge tone={stageTone(incident.verification_status)}>verification: {incident.verification_status}</Badge>
        {incident.resolved_at && <Badge>resolved {fmtDateTime(incident.resolved_at)}</Badge>}
      </div>
      {error && <p className="text-sm text-red-300">Could not load agent decisions: {error}</p>}
      {incident.state_reconciled && <p className="text-xs text-slate-400">Shown state reconciled with the recorded verification: {incident.state_reconciled}</p>}
      <RunCard incidentId={incident.incident_id} />
      <RcaPanel incident={incident} />
      <SloRecovery incident={incident} />
      <AsyncRecovery incident={incident} />
      <Faults incident={incident} />
      <Strategy incident={incident} />
      <AdaptiveRecovery incident={incident} />
      <CrossSystem incident={incident} />
      <Simulation incident={incident} />
      <Timeline incident={incident} decisions={decisions ?? []} />
      <Traces systemId={incident.system_id} incidentId={incident.incident_id} />
      <SimilarIncidentsCard incidentId={incident.incident_id} />
    </div>
  )
}

export default function Incidents({ incidents }: { incidents: Incident[] }) {
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const { data: runs } = usePoll(api.orchestrationRuns, POLL_MS, 'orch-runs')
  const selected = incidents.find((i) => i.incident_id === selectedId) ?? incidents[0] ?? null

  return (
    <Card title="Incidents" right={<span className="text-xs text-slate-500">{incidents.length} total</span>}>
      {incidents.length === 0 ? (
        <p className="text-sm text-slate-400">No incidents recorded for this system yet. The agents are watching.</p>
      ) : (
        <div className="grid gap-4 lg:grid-cols-[320px_1fr]">
          <div className="max-h-[70vh] space-y-2 overflow-y-auto pr-1">
            {incidents.map((i) => (
              <IncidentRow key={i.incident_id} incident={i} selected={i.incident_id === selected?.incident_id} onSelect={() => setSelectedId(i.incident_id)} run={runs?.find((r) => r.incident_id === i.incident_id)} />
            ))}
          </div>
          {selected && <Detail key={selected.incident_id} incident={selected} />}
        </div>
      )}
    </Card>
  )
}
