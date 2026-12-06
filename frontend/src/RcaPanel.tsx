import type { CausalRole, Incident, RcaQuality, RcaRecord } from './api'
import { api } from './api'
import { fmtDateTime, type Tone } from './format'
import { Badge, Card } from './ui'
import { usePoll } from './usePoll'

const ROLE: Record<CausalRole, { label: string; tone: Tone; hint: string }> = {
  root_cause: { label: 'root cause', tone: 'bad', hint: 'evidence of its own; nothing deeper explains it' },
  independent_failure: { label: 'independent failure', tone: 'bad', hint: 'one of several causes with evidence of their own' },
  cascading_failure: { label: 'cascading failure', tone: 'warn', hint: 'fails because a dependency fails; evidence ties the two together' },
  symptom: { label: 'symptom', tone: 'warn', hint: 'explained by a failing dependency in the graph; no evidence ties the two together' },
  correlated_event: { label: 'correlated event', tone: 'info', hint: 'fails at the same time; causality is not shown' },
  unknown: { label: 'unknown', tone: 'mute', hint: 'not enough evidence' },
}
const VERDICT: Record<string, { label: string; tone: Tone }> = {
  conclusive: { label: 'conclusive', tone: 'ok' },
  weak: { label: 'weak evidence', tone: 'warn' },
  inconclusive: { label: 'INCONCLUSIVE', tone: 'bad' },
}
const QUALITY_TONE: Record<string, Tone> = { sufficient: 'ok', weak: 'warn', insufficient: 'bad' }
const OUTCOME: Record<string, { label: string; tone: Tone }> = {
  fixed: { label: 'verification passed', tone: 'ok' },
  not_fixed: { label: 'did not fix the system', tone: 'bad' },
  not_applied: { label: 'not carried out', tone: 'mute' },
  unknown: { label: 'no verification', tone: 'mute' },
}

function Chip({ children }: { children: string }) {
  return <span className="rounded border border-slate-700 bg-slate-900 px-1.5 py-0.5 font-mono text-[11px] text-slate-300">{children}</span>
}

function QualityRow({ q, role }: { q: RcaQuality; role?: CausalRole }) {
  return (
    <div className="space-y-1 rounded border border-slate-800 bg-slate-950/50 p-2 text-xs text-slate-300">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-semibold text-slate-100">{q.service}</span>
        {role && <Badge tone={ROLE[role].tone}>{ROLE[role].label}</Badge>}
        <Badge tone={QUALITY_TONE[q.verdict]}>evidence {q.verdict}</Badge>
        <span className="text-slate-500">quality {q.score.toFixed(2)} (sufficient ≥ {q.thresholds.sufficient}, weak ≥ {q.thresholds.weak})</span>
      </div>
      <div className="h-1.5 w-full overflow-hidden rounded bg-slate-800">
        <div className={`h-full ${q.verdict === 'sufficient' ? 'bg-emerald-500' : q.verdict === 'weak' ? 'bg-amber-500' : 'bg-red-500'}`} style={{ width: `${Math.round(q.score * 100)}%` }} />
      </div>
      <div className="flex flex-wrap gap-x-4 gap-y-1 text-slate-400">
        <span>{q.independent_sources} independent source(s): {q.source_families.join(', ') || 'none'}</span>
        <span>trust {q.trust.toFixed(2)}</span>
        <span>freshness {q.freshness == null ? 'unknown' : `${Math.round(q.freshness * 100)}%`}</span>
        <span>{q.duplicates} record(s) add nothing</span>
      </div>
      {q.supporting.length > 0 && (
        <div className="flex flex-wrap items-center gap-1"><span className="text-emerald-300">supports:</span>{q.supporting.slice(0, 8).map((id) => <Chip key={id}>{id}</Chip>)}</div>
      )}
      {q.contradicting.map((c, i) => <div key={i} className="text-red-300">contradicts: {c}</div>)}
      {q.missing.map((m, i) => <div key={i} className="text-amber-300">missing: {m}</div>)}
      {q.priors.length > 0 && <div className="text-slate-500">not counted as evidence of the cause: {q.priors.join(', ')}</div>}
    </div>
  )
}

function Body({ rca, deps, affected }: { rca: RcaRecord; deps: Record<string, string[]>; affected: string[] }) {
  const v = VERDICT[rca.verdict.state] ?? { label: rca.verdict.state, tone: 'mute' as Tone }
  const roleOf = (s: string) => rca.causal.roles.find((r) => r.service === s)?.role
  const first = rca.temporal.onsets[0]
  const t0 = first ? new Date(first.at).getTime() : 0
  return (
    <div className="space-y-4 text-sm">
      <div className="rounded-lg border border-slate-800 bg-slate-950/50 p-3">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-xs uppercase tracking-wide text-slate-500">Final decision</span>
          <Badge tone={v.tone}>{v.label}</Badge>
          <span className="font-semibold text-slate-100">{rca.verdict.state === 'inconclusive' ? `leading hypothesis: ${rca.verdict.top} (not established)` : rca.verdict.top}</span>
        </div>
        {rca.verdict.reasons.map((r, i) => <div key={i} className="mt-1 text-xs text-slate-300">{r}</div>)}
        {rca.later_check && <div className="mt-1 text-xs text-sky-300">Later check (round {rca.later_check.round}): {rca.later_check.note}</div>}
        <div className="mt-1 text-[11px] text-slate-500">Scores are measured from the evidence by fixed rules. The model's own confidence is not used as a probability.</div>
      </div>

      <section className="space-y-2">
        <h4 className="text-xs font-semibold uppercase tracking-wide text-slate-500">Roles: cause or symptom?</h4>
        {rca.causal.roles.map((r) => (
          <div key={r.service} className="rounded border border-slate-800 bg-slate-950/50 p-2 text-xs text-slate-300">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-semibold text-slate-100">{r.service}</span>
              <Badge tone={ROLE[r.role].tone} title={ROLE[r.role].hint}>{ROLE[r.role].label}</Badge>
              <span className="text-slate-500">basis: {r.basis}</span>
              {r.caused_by.length > 0 && <span className="text-slate-400">caused by {r.caused_by.join(', ')}</span>}
            </div>
            {r.reasons.map((x, i) => <div key={i} className="mt-0.5">{x}</div>)}
            {r.temporal && <div className={`mt-0.5 ${r.temporal_contradicts ? 'text-amber-300' : 'text-slate-400'}`}>time: {r.temporal}</div>}
          </div>
        ))}
        {rca.causal.notes.map((n, i) => <div key={i} className="text-xs text-slate-400">{n}</div>)}
      </section>

      <section className="space-y-1">
        <h4 className="text-xs font-semibold uppercase tracking-wide text-slate-500">Service dependencies (caller → dependency)</h4>
        <div className="flex flex-col gap-1 text-xs text-slate-300">
          {Object.entries(deps).map(([svc, ds]) => (
            <div key={svc} className="flex flex-wrap items-center gap-1">
              <span className={affected.includes(svc) ? 'font-semibold text-slate-100' : 'text-slate-500'}>{svc}</span>
              {roleOf(svc) && <Badge tone={ROLE[roleOf(svc)!].tone}>{ROLE[roleOf(svc)!].label}</Badge>}
              <span className="text-slate-600">→</span>
              {ds.length === 0 ? <span className="text-slate-600">no dependencies</span> : ds.map((d) => <span key={d} className={affected.includes(d) ? 'text-slate-200' : 'text-slate-500'}>{d}</span>)}
            </div>
          ))}
        </div>
      </section>

      <section className="space-y-1">
        <h4 className="text-xs font-semibold uppercase tracking-wide text-slate-500">Timeline of first anomalies (order is a hint, not proof of cause)</h4>
        {rca.temporal.onsets.length === 0 && <div className="text-xs text-slate-400">No usable timestamps: the order of events is unknown.</div>}
        {rca.temporal.onsets.map((o) => (
          <div key={o.service} className="flex flex-wrap items-center gap-2 text-xs text-slate-300">
            <span className="w-16 text-right font-mono text-slate-500">+{((new Date(o.at).getTime() - t0) / 1000).toFixed(1)} s</span>
            <span className="font-semibold text-slate-100">{o.service}</span>
            <span className="text-slate-500">{fmtDateTime(o.at)} · {o.source}{o.exact ? '' : ' (coarse)'}</span>
          </div>
        ))}
        {rca.temporal.notes.map((n, i) => <div key={i} className="text-xs text-amber-300">{n}</div>)}
      </section>

      <section className="space-y-2">
        <h4 className="text-xs font-semibold uppercase tracking-wide text-slate-500">Hypotheses and the quality of their evidence</h4>
        {Object.values(rca.quality).map((q) => <QualityRow key={q.service} q={q} role={roleOf(q.service)} />)}
      </section>

      {rca.missing_evidence.length > 0 && (
        <section className="space-y-1">
          <h4 className="text-xs font-semibold uppercase tracking-wide text-slate-500">Missing evidence</h4>
          {rca.missing_evidence.map((m, i) => <div key={i} className="text-xs text-amber-300">{m}</div>)}
        </section>
      )}

      <section className="space-y-2">
        <h4 className="text-xs font-semibold uppercase tracking-wide text-slate-500">First and updated diagnosis</h4>
        <div className="flex flex-wrap items-center gap-2 text-xs text-slate-300">
          <span>first guess <span className="font-semibold text-slate-100">{rca.diagnosis.initial.top}</span></span>
          <span className="text-slate-600">→</span>
          <span>after weighing the evidence <span className="font-semibold text-slate-100">{rca.diagnosis.final.top}</span></span>
          {rca.diagnosis.changed ? <Badge tone="warn">changed</Badge> : <Badge tone="ok">confirmed</Badge>}
          {rca.reused_previous_result && <Badge tone="info">model not asked again: same evidence</Badge>}
        </div>
        {rca.diagnosis.reason && <div className="text-xs text-slate-300">why: {rca.diagnosis.reason}</div>}
        {rca.diagnosis.revisions.map((r, i) => (
          <div key={i} className="rounded border border-slate-800 bg-slate-950/50 px-2 py-1 text-xs text-slate-300">
            <span className="font-semibold text-slate-500">step {r.round}</span> · {r.step} · leader <span className="font-semibold text-slate-100">{r.top ?? '—'}</span>
            {r.changed && <span className="ml-2 text-amber-300">changed</span>}
            {r.tests.length > 0 && <span className="ml-2 text-slate-500">tests: {r.tests.join(', ')}</span>}
            {r.evidence_added.length > 0 && <span className="ml-2 text-slate-500">new evidence: {r.evidence_added.join(', ')}</span>}
            {r.reason && <div className="text-slate-400">{r.reason}</div>}
          </div>
        ))}
        {rca.history.length > 1 && (
          <div className="space-y-1">
            <div className="text-xs text-slate-500">Across analysis rounds (nothing is overwritten)</div>
            {rca.history.map((h, i) => (
              <div key={i} className="text-xs text-slate-300">
                round {h.round} · {fmtDateTime(h.at)} · {h.initial_top} → <span className="font-semibold text-slate-100">{h.final_top}</span> · {h.state}
                {h.reused_previous_result ? ' · reused' : ''}
                {h.previous_round_change_reason && <div className="text-amber-300">changed since the previous round: {h.previous_round_change_reason}</div>}
              </div>
            ))}
          </div>
        )}
      </section>

      {rca.feedback.length > 0 && (
        <section className="space-y-2">
          <h4 className="text-xs font-semibold uppercase tracking-wide text-slate-500">What happened after earlier recovery actions</h4>
          {rca.feedback.map((f, i) => {
            const o = OUTCOME[f.outcome]
            return (
              <div key={i} className="rounded border border-slate-800 bg-slate-950/50 p-2 text-xs text-slate-300">
                <div className="flex flex-wrap items-center gap-2">
                  <span>round {f.round}: {f.action_type} {f.target ?? ''}</span>
                  <Badge tone={o.tone}>{o.label}</Badge>
                  {f.still_failing.length > 0 && <span className="text-red-300">still failing: {f.still_failing.join(', ')}</span>}
                </div>
                {f.caveats.map((c, j) => <div key={j} className="text-slate-500">{c}</div>)}
              </div>
            )
          })}
        </section>
      )}
    </div>
  )
}

/** Root-cause reasoning of one incident: roles, time order, evidence quality, first vs corrected diagnosis, recovery feedback. Nothing is invented: no record, no panel content. */
export default function RcaPanel({ incident }: { incident: Incident }) {
  const { data } = usePoll(() => api.incidentRca(incident.incident_id), 5000, `incident-rca-${incident.incident_id}`)
  if (!data) return null
  return (
    <Card title="Root cause analysis">
      {data.available && data.rca ? <Body rca={data.rca} deps={data.dependencies} affected={data.affected_services} /> : <p className="text-xs text-slate-400">{data.reason ?? 'No causal analysis is recorded for this incident.'}</p>}
    </Card>
  )
}
