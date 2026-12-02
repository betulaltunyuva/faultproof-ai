import { useState } from 'react'
import { api, type AblationGroup, type AblationRate } from './api'
import { Badge, Card } from './ui'
import { usePoll } from './usePoll'

/** A rate as a bar with its 95% interval and the k/n printed next to it (no number without its denominator). */
function RateBar({ rate }: { rate: AblationRate }) {
  const pct = (v: number | null) => `${(v ?? 0) * 100}%`
  return (
    <div className="flex items-center gap-2">
      <div className="relative h-4 flex-1 rounded bg-slate-800/60">
        {rate.n > 0 && (
          <>
            <div className="absolute inset-y-0 left-0 rounded bg-sky-500/70" style={{ width: pct(rate.value) }} />
            <div className="absolute top-1/2 h-0.5 -translate-y-1/2 bg-slate-100" style={{ left: pct(rate.low), width: `${((rate.high ?? 0) - (rate.low ?? 0)) * 100}%` }} />
          </>
        )}
      </div>
      <span className="w-40 shrink-0 text-right text-xs text-slate-300">{rate.text}</span>
    </div>
  )
}

function Group({ group }: { group: AblationGroup }) {
  const metrics: [keyof AblationGroup['variants'][number]['metrics'], string][] = [
    ['rca_top1', 'Root cause Top-1'],
    ['end_to_end_recovery', 'End-to-end recovery'],
    ['false_claims', 'False recovery claims (lower is better)'],
  ]
  return (
    <div className="space-y-4">
      <div className="flex items-center gap-2">
        <Badge tone={group.real_llm ? 'ok' : 'info'}>{group.real_llm ? `real LLM (${group.provider})` : 'MOCK LLM: pipeline check, not evidence about a real model'}</Badge>
      </div>
      {metrics.map(([key, label]) => (
        <div key={key} className="space-y-1">
          <div className="text-xs font-semibold uppercase tracking-wide text-slate-400">{label}</div>
          {group.variants.map((v) => (
            <div key={v.variant} className="grid grid-cols-[150px_1fr] items-center gap-2 text-xs">
              <span className="truncate text-slate-300" title={v.title}>
                {v.variant}
              </span>
              <RateBar rate={v.metrics[key]} />
            </div>
          ))}
        </div>
      ))}
      <div>
        <div className="mb-1 text-xs font-semibold uppercase tracking-wide text-slate-400">What the data supports</div>
        <ul className="space-y-0.5 text-xs text-slate-300">
          {group.steps.map((s) => (
            <li key={`${s.from}-${s.to}-${s.metric}`}>
              <span className="text-slate-500">
                {s.from} → {s.to} · {s.metric}:
              </span>{' '}
              {s.verdict}
            </li>
          ))}
        </ul>
      </div>
      <div className="overflow-x-auto">
        <table className="w-full min-w-[520px] text-xs">
          <thead className="text-left text-slate-400">
            <tr>
              <th className="py-1">System</th>
              <th>Runs done / total</th>
              <th>Unfinished</th>
              <th>LLM calls (median)</th>
              <th>Failed calls</th>
            </tr>
          </thead>
          <tbody>
            {group.variants.map((v) => (
              <tr key={v.variant} className="border-t border-slate-800 text-slate-300">
                <td className="py-1">{v.variant}</td>
                <td>
                  {v.completed}/{v.runs}
                </td>
                <td>{v.incomplete_rate == null ? 'n/a' : `${Math.round(v.incomplete_rate * 100)}%`}</td>
                <td>{v.llm ? (v.llm.calls_per_run ? v.llm.calls_per_run.median : 'no data') : 'no LLM'}</td>
                <td>{v.llm ? (v.llm.failed_calls_total ?? 'no data') : 'no LLM'}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  )
}

/** Ablation studies written by scripts/run_ablation.py. Nothing is shown until one has really been run. */
export default function Ablation() {
  const names = usePoll(api.ablationNames, 15000, 'ablation-names')
  const [picked, setPicked] = useState<string | null>(null)
  const name = picked ?? names.data?.[0] ?? null
  const study = usePoll(name ? () => api.ablation(name) : null, 30000, `ablation-${name}`)

  return (
    <Card title="Ablation study: which part of the system adds what">
      {names.data && names.data.length === 0 && (
        <p className="text-sm text-slate-400">
          No ablation study has been run yet, so there are no numbers to show. Run{' '}
          <code className="rounded bg-slate-800 px-1">scripts\run_ablation.py</code> (see experiments/README.md); the results appear here.
        </p>
      )}
      {names.data && names.data.length > 1 && (
        <select value={name ?? ''} onChange={(e) => setPicked(e.target.value)} className="mb-3 rounded-md border border-slate-700 bg-slate-900 px-2 py-1 text-sm">
          {names.data.map((n) => (
            <option key={n}>{n}</option>
          ))}
        </select>
      )}
      {study.data && (
        <div className="space-y-6">
          <ul className="space-y-0.5 text-xs text-slate-400">
            {study.data.definitions.map((d) => (
              <li key={d.id}>
                <b className="text-slate-300">{d.id}</b>: {d.definition}
              </li>
            ))}
          </ul>
          {study.data.groups.map((g) => (
            <Group key={g.provider} group={g} />
          ))}
          {study.data.notes.map((n) => (
            <p key={n} className="text-[11px] text-slate-500">
              {n}
            </p>
          ))}
        </div>
      )}
    </Card>
  )
}
