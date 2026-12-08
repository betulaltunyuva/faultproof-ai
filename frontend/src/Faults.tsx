import type { Fault, Incident } from './api'
import { actionText, type Tone } from './format'
import { RECOVERY_STATE, activeFaults } from './faultState'
import { Badge } from './ui'

const FAULT_STATUS: Record<Fault['status'], { label: string; tone: Tone }> = {
  detected: { label: 'detected', tone: 'info' },
  planned: { label: 'planned', tone: 'info' },
  awaiting_approval: { label: 'waiting for approval', tone: 'warn' },
  recovering: { label: 'recovering', tone: 'info' },
  recovered: { label: 'recovered and verified', tone: 'ok' },
  failed: { label: 'recovery failed', tone: 'bad' },
  needs_attention: { label: 'needs attention', tone: 'warn' },
  inconclusive: { label: 'inconclusive', tone: 'mute' },
}

function Chip({ children }: { children: string }) {
  return <span className="rounded bg-slate-800 px-1.5 py-0.5 font-mono text-[11px] text-slate-300">{children}</span>
}

/**
 * One card per independent root cause: its own evidence, its own action, its own verification.
 * Shown only for incidents that were analysed as multi-fault; everything comes from the stored incident.
 */
export default function Faults({ incident }: { incident: Incident }) {
  if (incident.faults.length === 0) return null
  const total = incident.faults.length
  const recovered = incident.faults.length - activeFaults(incident).length
  const overall = incident.recovery_state ? RECOVERY_STATE[incident.recovery_state] : null
  return (
    <section className="space-y-3 rounded-lg border border-slate-700 bg-slate-900/60 p-3">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-sm font-semibold uppercase tracking-wide text-slate-300">
          {total} independent fault{total > 1 ? 's' : ''}
        </h3>
        {overall ? <Badge tone={overall.tone}>{overall.label}</Badge> : <Badge tone="info">in progress</Badge>}
        <span className="text-xs text-slate-400">
          {recovered} of {total} verified recovered
        </span>
      </div>
      <ul className="grid gap-3 lg:grid-cols-2">
        {incident.faults.map((f) => {
          const s = FAULT_STATUS[f.status]
          return (
            <li key={f.fault_id} className="space-y-1.5 rounded-md border border-slate-800 bg-slate-950/50 p-3 text-xs">
              <div className="flex flex-wrap items-center gap-2 text-sm">
                <span className="font-mono text-slate-500">{f.fault_id}</span>
                <span className="font-semibold text-slate-100">{f.root_cause}</span>
                <Badge tone={s.tone}>{s.label}</Badge>
                {f.risk_level && <Badge tone={f.risk_level === 'low' ? 'ok' : f.risk_level === 'medium' ? 'warn' : 'bad'}>{f.risk_level} risk</Badge>}
                {!f.model_named && <Badge tone="info">found by evidence, not named by the model</Badge>}
              </div>
              <div className="text-slate-400">
                affects: <span className="text-slate-300">{f.affected_services.join(', ')}</span>
                {f.masked_by.length > 0 && <> · has its own cause although {f.masked_by.join(', ')} also fails</>}
                {f.depends_on.length > 0 && <> · repaired after {f.depends_on.join(', ')}</>}
              </div>
              <div className="flex flex-wrap items-center gap-1">
                <span className="text-slate-500">evidence:</span>
                {f.evidence_ids.slice(0, 6).map((id) => (
                  <Chip key={id}>{id}</Chip>
                ))}
              </div>
              {f.action ? (
                <div className="text-slate-300">
                  action: <b>{actionText(f.action)}</b>
                  {f.rationale && <span className="text-slate-500"> · {f.rationale}</span>}
                </div>
              ) : (
                <div className="text-amber-300">no automatic action planned</div>
              )}
              {f.expected_impact && <div className="text-slate-500">expected impact: {f.expected_impact}</div>}
              <div className="text-slate-400">
                safety: {f.safety_decision} · recovery: {f.recovery_status} · verification: {f.verification_status}
                {f.attempts > 0 && <> · {f.attempts} attempt(s)</>}
              </div>
              {f.verification_summary && <div className="text-slate-500">{f.verification_summary}</div>}
              {f.notes.slice(-2).map((n) => (
                <div key={n} className="text-amber-300/80">
                  {n}
                </div>
              ))}
            </li>
          )
        })}
      </ul>
      <FaultTimeline incident={incident} />
    </section>
  )
}

/** When each service was first seen failing (Monitoring) next to when its fault was repaired, one line per service. */
function FaultTimeline({ incident }: { incident: Incident }) {
  const rows = Object.entries(incident.service_first_seen).sort((a, b) => a[1].localeCompare(b[1]))
  if (rows.length < 2) return null
  return (
    <div className="text-xs text-slate-400">
      <div className="mb-1 font-semibold uppercase tracking-wide text-slate-500">First seen failing</div>
      <ul className="flex flex-wrap gap-x-4 gap-y-1">
        {rows.map(([service, at]) => (
          <li key={service}>
            <span className="text-slate-300">{service}</span> {new Date(at).toLocaleTimeString()}
          </li>
        ))}
      </ul>
    </div>
  )
}
