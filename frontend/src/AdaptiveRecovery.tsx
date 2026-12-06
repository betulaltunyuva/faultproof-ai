import type { AdaptiveOutcome, AdaptiveRound, Incident } from './api'
import { api } from './api'
import type { Tone } from './format'
import { Badge } from './ui'
import { usePoll } from './usePoll'

const RESULT: Record<string, { label: string; tone: Tone }> = {
  success: { label: 'verified success', tone: 'ok' },
  failure: { label: 'verified failure', tone: 'bad' },
  inconclusive: { label: 'inconclusive (not used for learning)', tone: 'mute' },
  not_executed: { label: 'nothing was executed', tone: 'warn' },
}
const SLO: Record<string, { label: string; tone: Tone }> = {
  met: { label: 'SLO met', tone: 'ok' },
  violated: { label: 'SLO violated', tone: 'bad' },
  partially_met: { label: 'SLO partly met', tone: 'warn' },
  insufficient_data: { label: 'SLO: not enough data, no conclusion', tone: 'mute' },
  not_defined: { label: 'no SLO defined', tone: 'mute' },
}
const KIND: Record<string, string> = {
  first_decision: 'first decision',
  selection_changed: 'decision changed',
  unchanged: 'decision unchanged',
  simulation_changed: 'changed by simulation',
  abstained: 'chose not to act',
}

function pct(v: unknown): string {
  return typeof v === 'number' ? `${(v * 100).toFixed(1)}%` : 'not measured'
}

function Outcome({ o }: { o: AdaptiveOutcome }) {
  const r = RESULT[o.result] ?? RESULT.inconclusive
  const slo = SLO[o.slo.status ?? ''] ?? null
  const after = o.slo.after as Record<string, unknown> | undefined
  return (
    <div className="space-y-1 rounded-md border border-slate-800 bg-slate-950/50 p-2 text-xs">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-mono text-slate-500">{o.outcome_id}</span>
        <span className="text-slate-200">{o.actions.map((a) => `${a.type} ${a.target ?? ''}`).join(' + ') || 'no action'}</span>
        <Badge tone={r.tone}>{r.label}</Badge>
        {slo && <Badge tone={slo.tone}>{slo.label}</Badge>}
        {o.fault_ids.length > 0 && <Badge>{o.fault_ids.join(', ')}</Badge>}
      </div>
      <div className="text-slate-400">{o.reason}</div>
      {o.result !== 'not_executed' && (
        <div className="grid gap-1 text-slate-400 sm:grid-cols-2">
          <div>
            <span className="text-slate-500">before: </span>
            failing {o.state_before.affected_services?.join(', ') || 'none recorded'}
            {(o.state_before.slo_breaches?.length ?? 0) > 0 && <> · SLO: {o.state_before.slo_breaches?.join('; ')}</>}
          </div>
          <div>
            <span className="text-slate-500">after: </span>
            {o.verification.state ?? 'not verified'}
            {(o.state_after.unhealthy_after?.length ?? 0) > 0 && <> · still unhealthy {o.state_after.unhealthy_after?.join(', ')}</>}
            {after && <> · error rate {pct(after.error_rate)} · p95 {typeof after.p95_s === 'number' ? `${(after.p95_s * 1000).toFixed(0)} ms` : 'not measured'}</>}
            {o.recovery_time_s != null && <> · {o.recovery_time_s.toFixed(1)} s from action to verification</>}
          </div>
        </div>
      )}
      {o.side_effects.map((e) => (
        <div key={e.detail} className="text-slate-500">
          side effect ({e.kind}): {e.detail}
        </div>
      ))}
      {o.failure && (
        <div className="rounded bg-red-500/10 px-2 py-1 text-red-200/90">
          failure analysis: <b>{o.failure.category.replace(/_/g, ' ')}</b> ({o.failure.certainty}) · {o.failure.facts.join(' · ')} · next step: {o.failure.next_step.replace(/_/g, ' ')}
          {o.failure.return_to_diagnosis && ' (diagnosis is re-examined)'}
        </div>
      )}
    </div>
  )
}

function Round({ r }: { r: AdaptiveRound }) {
  const last = r.changes[r.changes.length - 1]
  return (
    <div className="space-y-2 rounded-md border border-slate-800 bg-slate-950/40 p-3 text-xs">
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <span className="text-xs text-slate-500">round {r.round}</span>
        <span className="text-xs text-slate-500">diagnosis: {r.cause || 'n/a'}</span>
        {r.selected ? <Badge tone="ok">selected: {r.selected.label}</Badge> : <Badge tone="warn">nothing selected</Badge>}
        {r.selected?.risk && <Badge tone={r.selected.risk === 'low' ? 'ok' : r.selected.risk === 'medium' ? 'warn' : 'bad'}>{r.selected.risk} risk</Badge>}
        {r.safety && <Badge tone={r.safety.decision === 'approved' ? 'ok' : 'bad'}>safety: {r.safety.decision}</Badge>}
        {r.approval && <Badge tone={r.approval.decision === 'approved' ? 'ok' : 'warn'}>approval: {r.approval.decision}</Badge>}
      </div>
      {r.abstention?.abstain && (
        <div className="rounded border border-amber-500/40 bg-amber-500/10 px-2 py-1 text-amber-200">
          <b>The system chose not to act automatically</b> ({r.abstention.outcome.replace(/_/g, ' ')}): {r.abstention.reasons.map((x) => `${x.code}: ${x.detail}`).join(' | ')}
        </div>
      )}
      {last && last.kind !== 'first_decision' && (
        <div className="text-slate-300">
          <Badge tone={last.kind === 'selection_changed' ? 'warn' : 'mute'}>{KIND[last.kind] ?? last.kind}</Badge>{' '}
          {last.from_plan ?? 'none'} → {last.to_plan ?? 'none'} — {last.reasons.join('; ')}
          {last.new_evidence.length > 0 && <span className="text-slate-500"> (new evidence: {last.new_evidence.join(', ')})</span>}
        </div>
      )}
      <ul className="space-y-1">
        {r.alternatives.map((a) => (
          <li key={a.plan_id} className="rounded border border-slate-800 px-2 py-1">
            <span className="font-mono text-slate-500">#{a.rank ?? '-'} {a.plan_id}</span> <span className="text-slate-100">{a.label}</span>{' '}
            <Badge tone={a.status === 'selected' ? 'ok' : a.status === 'eliminated' ? 'bad' : 'info'}>{a.status}</Badge>
            {a.score != null && <span className="text-slate-400"> · comparison score {a.score} (not a probability)</span>}
            {a.risk && <span className="text-slate-400"> · {a.risk} risk</span>}
            <span className="text-slate-400"> · simulation: {a.simulated === 'not_simulated' ? 'not simulated' : a.simulated.replace(/_/g, ' ').toLowerCase()}</span>
            {a.eliminated_because.length > 0 && <div className="text-red-300/90">eliminated ({a.elimination_kind}): {a.eliminated_because.join(' | ')}</div>}
            {(a.learned.used > 0 || a.learned.notes.length > 0) && (
              <div className="text-slate-400">
                learned from verified outcomes: {a.learned.used > 0 ? `net ${a.learned.net.toFixed(2)} from ${a.learned.used}` : 'nothing comparable'} — {a.learned.notes.join('; ')}
              </div>
            )}
            {a.memory_history.map((h) => (
              <div key={h} className="text-slate-500">
                incident memory: {h}
              </div>
            ))}
          </li>
        ))}
      </ul>
      {r.simulation && (
        <div className="text-slate-400">
          counterfactual simulation of the selected plan: <b className="text-slate-200">{r.simulation.status === 'not_simulated' ? 'not simulated' : r.simulation.status.replace(/_/g, ' ').toLowerCase()}</b>
          {r.simulation.summary && <> · {r.simulation.summary}</>} <span className="text-slate-500">({r.simulation.source})</span>
        </div>
      )}
      {r.outcomes.map((o) => (
        <Outcome key={o.outcome_id} o={o} />
      ))}
      {r.next_decision && (
        <div className="text-slate-400">
          then, in round {r.next_decision.round}: {r.next_decision.selected ? `selected ${r.next_decision.selected}` : `no automatic action (${r.next_decision.decision.replace(/_/g, ' ')})`}
        </div>
      )}
    </div>
  )
}

/** Adaptive recovery decision: why a plan was chosen, what the alternatives, history, simulation and safety said, whether the decision changed and what really happened. */
export default function AdaptiveRecovery({ incident }: { incident: Incident }) {
  const { data } = usePoll(() => api.incidentAdaptive(incident.incident_id), 3000, `adp-${incident.incident_id}`)
  if (!data || data.rounds.length === 0) return null
  const stats = data.learning.system_outcomes
  return (
    <section className="space-y-3 rounded-lg border border-slate-700 bg-slate-900/60 p-3">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-sm font-semibold uppercase tracking-wide text-slate-300">Adaptive recovery decision</h3>
        {data.overall === 'FULLY_RECOVERED' ? <Badge tone="ok">all faults verified recovered</Badge> : <Badge tone="mute">not fully recovered (or not verified)</Badge>}
        <Badge tone="mute" title={data.learning.rule}>
          verified outcomes recorded for this system: {stats.trusted ?? 0} trusted of {stats.total ?? 0}
        </Badge>
      </div>
      <p className="text-xs text-slate-500">{data.disclaimers.join(' ')}</p>
      {Object.keys(data.faults).length > 0 && (
        <div className="flex flex-wrap gap-2 text-xs">
          {Object.entries(data.faults).map(([id, st]) => (
            <Badge key={id} tone={st === 'recovered' ? 'ok' : st === 'failed' || st === 'needs_attention' ? 'bad' : 'warn'}>
              {id}: {st}
            </Badge>
          ))}
        </div>
      )}
      {data.rounds.map((r) => (
        <Round key={r.set_id} r={r} />
      ))}
    </section>
  )
}
