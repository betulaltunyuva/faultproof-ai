import type { Incident, StrategyItem, StrategySetView } from './api'
import { api } from './api'
import type { Tone } from './format'
import { Badge } from './ui'
import { usePoll } from './usePoll'

const STATUS: Record<string, { label: string; tone: Tone }> = {
  selected: { label: 'selected', tone: 'ok' },
  alternative: { label: 'alternative', tone: 'info' },
  eliminated: { label: 'eliminated', tone: 'bad' },
  candidate: { label: 'candidate', tone: 'mute' },
}
const DECISION: Record<string, { label: string; tone: Tone }> = {
  selected: { label: 'a strategy was selected', tone: 'ok' },
  needs_attention: { label: 'NEEDS ATTENTION: no safe strategy left, nothing was executed', tone: 'warn' },
  defer_to_safety: { label: 'no strategy passed the policy checks: the Safety Agent refuses', tone: 'warn' },
  pending: { label: 'pending', tone: 'mute' },
}

function Item({ s }: { s: StrategyItem }) {
  const st = STATUS[s.status] ?? STATUS.candidate
  return (
    <li className={`space-y-1.5 rounded-md border p-3 text-xs ${s.status === 'selected' ? 'border-emerald-500/50 bg-emerald-500/5' : 'border-slate-800 bg-slate-950/50'}`}>
      <div className="flex flex-wrap items-center gap-2 text-sm">
        {s.rank != null && <span className="font-mono text-slate-500">#{s.rank}</span>}
        <span className="font-mono text-slate-500">{s.plan_id}</span>
        <span className="font-semibold text-slate-100">{s.label}</span>
        <Badge tone={st.tone}>{st.label}</Badge>
        {s.risk_level && <Badge tone={s.risk_level === 'low' ? 'ok' : s.risk_level === 'medium' ? 'warn' : 'bad'}>{s.risk_level} risk</Badge>}
        {s.score && <Badge tone="info" title="A comparison of alternatives that passed every safety rule. Not a probability of success.">comparison score {s.score.total}</Badge>}
        {s.required_permissions.includes('human approval') && <Badge tone="warn">needs human approval</Badge>}
      </div>
      <div className="text-slate-500">{s.source}</div>
      {s.eliminated && (
        <div className="text-red-300/90">
          eliminated ({s.elimination_kind}): {s.elimination_reasons.join(' | ')}
        </div>
      )}
      {s.expected_impact && <div className="text-slate-400">expected impact: {s.expected_impact}</div>}
      {s.affected_services.length > 0 && <div className="text-slate-400">also interrupts: {s.affected_services.join(', ')}</div>}
      {s.rollback && <div className="text-slate-400">rollback: {s.rollback}</div>}
      {s.evidence_ids.length > 0 && <div className="text-slate-500">evidence: {s.evidence_ids.join(', ')}</div>}
      {s.history.map((h) => (
        <div key={h} className="text-slate-500">
          history: {h}
        </div>
      ))}
      <div className="text-slate-400">
        simulation: <b className="text-slate-200">{s.simulated === 'not_simulated' ? 'not simulated' : s.simulated.replace(/_/g, ' ').toLowerCase()}</b>
        {s.simulation?.summary && <> · {s.simulation.summary}</>}
        {s.simulation?.recovery_time_s != null && <> · sandbox recovery {s.simulation.recovery_time_s.toFixed(1)} s</>}
      </div>
      {s.score && (
        <div className="text-slate-500">
          score parts: {Object.entries(s.score.weighted).map(([k, v]) => `${k.replace(/_/g, ' ')} ${v}`).join(' · ')}
          {s.score.notes.length > 0 && <> ({s.score.notes.join('; ')})</>}
        </div>
      )}
      <div className={s.real_outcome ? (s.real_outcome.verified ? 'text-emerald-300/90' : 'text-red-300/90') : 'text-slate-500'}>
        real system: {s.real_outcome ? `${s.real_outcome.verified ? 'verified' : 'NOT verified'} - ${s.real_outcome.summary}` : 'not executed / not verified'}
        {s.real_outcome && s.simulated !== 'not_simulated' && <span className="text-slate-500"> (simulation said: {s.simulated.replace(/_/g, ' ').toLowerCase()})</span>}
      </div>
    </li>
  )
}

function SetView({ set }: { set: StrategySetView }) {
  const d = DECISION[set.decision] ?? DECISION.pending
  return (
    <div className="space-y-2 rounded-md border border-slate-800 bg-slate-950/40 p-3">
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <span className="font-mono text-xs text-slate-500">{set.set_id}</span>
        <span className="text-xs text-slate-500">round {set.round}</span>
        <Badge tone={d.tone}>{d.label}</Badge>
      </div>
      {set.adapted_from.length > 0 && <div className="text-xs text-amber-300">after earlier failures: {set.adapted_from.join('; ')}</div>}
      <ul className="space-y-2">
        {[...set.strategies].sort((a, b) => (a.rank ?? 99) - (b.rank ?? 99)).map((s) => (
          <Item key={s.plan_id} s={s} />
        ))}
      </ul>
      <div className="rounded-md bg-slate-900 px-3 py-2 text-xs text-slate-300">
        <span className="font-semibold text-slate-200">Why: </span>
        {set.rationale}
      </div>
    </div>
  )
}

/** Strategy comparison / recovery decision: the alternatives, why one was selected and the others were not, and what really happened. */
export default function Strategy({ incident }: { incident: Incident }) {
  const { data } = usePoll(() => api.incidentStrategies(incident.incident_id), 3000, `str-${incident.incident_id}`)
  if (!data || data.length === 0) return null
  return (
    <section className="space-y-3 rounded-lg border border-slate-700 bg-slate-900/60 p-3">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-sm font-semibold uppercase tracking-wide text-slate-300">Recovery strategy comparison</h3>
        <span className="text-xs text-slate-500">hard safety rules first, then a transparent comparison; the Safety Agent and human approval still decide</span>
      </div>
      {data.map((s) => (
        <SetView key={s.set_id} set={s} />
      ))}
    </section>
  )
}
