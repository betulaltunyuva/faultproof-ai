import { CircleSlash } from 'lucide-react'
import { OUTCOME } from './labOutcome'
import type { LabExperimentDetail } from './api'
import { actionTextFromString, type Tone } from './format'
import { Badge } from './ui'
import { TONE_TEXT, TONE_PANEL } from './tones'

/** The headline verdict of a finished experiment. */
export function ResultCard({ d }: { d: LabExperimentDetail }) {
  const r = d.report
  if (!r) return null
  const o = OUTCOME[r.outcome] ?? { label: r.outcome, tone: 'mute' as Tone, sentence: '', icon: CircleSlash }
  const Icon = o.icon
  const facts: [string, string][] = [
    ['Detected', r.detected ? (r.mttd_s != null ? `after ${r.mttd_s} s` : 'yes') : 'no'],
    ['Root cause', r.rca_hits.length ? `${r.rca_hits.join(', ')} found` : `${r.root_causes.join(', ')} missed`],
    ['Action', actionTextFromString(r.proposed_action) || 'none'],
    ['Safety', r.safety_decision ?? '—'],
    ['Verification', r.verification_status ?? '—'],
    ['Total', r.duration_s != null ? `${r.duration_s} s` : '—'],
  ]
  return (
    <div className={`rounded-xl border p-4 ${TONE_PANEL[o.tone]}`} role="status">
      <div className="flex items-start gap-3">
        <Icon size={28} className={`mt-0.5 shrink-0 ${TONE_TEXT[o.tone]}`} aria-hidden />
        <div className="min-w-0">
          <div className={`text-lg font-bold ${TONE_TEXT[o.tone]}`}>{o.label}</div>
          <p className="text-sm text-slate-300">{o.sentence}</p>
        </div>
      </div>
      <dl className="mt-3 grid grid-cols-2 gap-x-4 gap-y-2 sm:grid-cols-3 lg:grid-cols-6">
        {facts.map(([k, v]) => (
          <div key={k} className="min-w-0">
            <dt className="text-[11px] uppercase tracking-wide text-slate-500">{k}</dt>
            <dd className="truncate text-sm text-slate-100" title={v}>{v}</dd>
          </div>
        ))}
      </dl>
      {r.cleanup_repaired.length > 0 && (
        <p className="mt-3 rounded-md bg-amber-500/10 px-3 py-2 text-xs text-amber-200">Repaired by the lab&apos;s cleanup, NOT by the agents: {r.cleanup_repaired.join('; ')}</p>
      )}
    </div>
  )
}

/** Every number of the report (collapsed by default). */
export function FullReport({ d }: { d: LabExperimentDetail }) {
  const r = d.report
  if (!r) return <p className="text-sm text-slate-400">The report is written when the experiment ends.</p>
  const rows: [string, string][] = [
    ['Detected', r.detected ? `yes${r.mttd_s != null ? `, after ${r.mttd_s} s` : ''}` : 'no'],
    ['Ground-truth root cause', r.root_causes.join(', ')],
    ['Diagnosis candidates', r.rca_candidates.join(', ') || '—'],
    ['Ground truth named', r.rca_hits.length ? r.rca_hits.join(', ') : 'none'],
    ['Proposed action', actionTextFromString(r.proposed_action) || '—'],
    ['Safety / recovery / verification', `${r.safety_decision ?? '—'} / ${r.recovery_status ?? '—'} / ${r.verification_status ?? '—'}`],
    ['System healthy at the end', r.system_healthy_at_end == null ? '—' : r.system_healthy_at_end ? 'yes' : 'NO'],
    ['Cleanup', r.cleanup_ok == null ? '—' : r.cleanup_ok ? 'completed' : 'INCOMPLETE'],
    ['Duration', r.duration_s != null ? `${r.duration_s} s` : '—'],
    ['Recovered by the agents', r.agents_recovered == null ? 'not measured' : r.agents_recovered ? 'yes: no injected fault was left for the cleanup' : 'NO'],
  ]
  return (
    <div className="space-y-3">
      <dl className="grid gap-x-6 gap-y-1 text-sm sm:grid-cols-2">
        {rows.map(([k, v]) => (
          <div key={k} className="flex justify-between gap-3 border-b border-slate-800/60 py-1">
            <dt className="text-slate-400">{k}</dt>
            <dd className="text-right text-slate-200">{v}</dd>
          </div>
        ))}
      </dl>
      {r.faults.length > 0 && (
        <ul className="space-y-1 text-xs">
          {r.faults.map((f) => (
            <li key={f.fault_id} className="flex flex-wrap gap-2 text-slate-300">
              <span className="font-mono text-slate-500">{f.fault_id}</span>
              <b>{f.root_cause}</b>
              <Badge tone={f.status === 'recovered' ? 'ok' : f.status === 'failed' ? 'bad' : 'warn'}>{f.status}</Badge>
              <span className="text-slate-500">{actionTextFromString(f.action) || 'no automatic action'} · verification {f.verification_status}</span>
            </li>
          ))}
        </ul>
      )}
      {r.notes.map((n) => (
        <p key={n} className="text-xs text-slate-400">{n}</p>
      ))}
    </div>
  )
}
