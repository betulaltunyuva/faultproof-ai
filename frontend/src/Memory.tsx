import { api, type MemoryRecord, type SimilarIncidents } from './api'
import { fmtDateTime, type Tone } from './format'
import { Badge, Card, Tip } from './ui'
import { usePoll } from './usePoll'

const OUTCOME_TONE: Record<string, Tone> = {
  recovered: 'ok',
  stopped_by_safety: 'warn',
  approval_denied: 'warn',
  approval_expired: 'warn',
  completed: 'info',
}
const RESULT_TONE: Record<string, Tone> = { success: 'ok', failed: 'bad', rejected: 'warn' }

function Chips({ items }: { items: string[] }) {
  return (
    <>
      {items.map((i) => (
        <span key={i} className="rounded bg-slate-800 px-1.5 py-0.5 font-mono text-[11px] text-slate-300">
          {i}
        </span>
      ))}
    </>
  )
}

function RecordRow({ r }: { r: MemoryRecord }) {
  return (
    <li className="space-y-1.5 rounded-lg border border-slate-800 bg-slate-950/40 p-3 text-sm">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-semibold text-slate-100">{r.incident_id}</span>
        <Badge tone={OUTCOME_TONE[r.outcome] ?? 'bad'}>{r.outcome.replace(/_/g, ' ')}</Badge>
        {r.diagnosis_correct === false && <Badge tone="bad">first diagnosis was wrong</Badge>}
        {r.diagnosis_correct === true && <Badge tone="ok">diagnosis confirmed</Badge>}
        <span className="ml-auto text-xs text-slate-500">{fmtDateTime(r.recorded_at)}</span>
      </div>
      <div className="text-xs text-slate-400">
        first diagnosis: <b className="text-slate-200">{r.predicted_root_cause ?? '—'}</b> · confirmed root cause:{' '}
        <b className="text-slate-200">{r.confirmed_root_cause ?? 'not confirmed'}</b>
      </div>
      {r.actions.length > 0 && (
        <div className="flex flex-wrap items-center gap-1.5 text-xs">
          {r.actions.map((a, i) => (
            <Badge key={i} tone={RESULT_TONE[a.result]}>
              {a.type} {a.target} → {a.result}
            </Badge>
          ))}
        </div>
      )}
      <div className="flex flex-wrap items-center gap-1 text-xs text-slate-500">
        <Chips items={r.signature.affected} />
        <Chips items={r.signature.error_kinds} />
        <Chips items={r.signature.edges} />
      </div>
    </li>
  )
}

export default function Memory() {
  const { data, error } = usePoll(api.memory, 10000, 'memory')
  return (
    <Card title="Incident memory">
      <p className="mb-3 flex items-center gap-2 text-sm text-slate-400">
        What the system has seen before and what it tried.
        <Tip text="Includes failures and wrong diagnoses. Only features are stored (affected services, error kinds, failing links), never raw logs; secrets are redacted. A past fix is never re-approved: every action goes through Safety again." align="left" />
      </p>
      {error && <p className="text-sm text-red-300">{error}</p>}
      {data && data.length === 0 && <p className="text-sm text-slate-400">No incident has been recorded yet.</p>}
      <ul className="space-y-2">{data?.map((r) => <RecordRow key={r.incident_id} r={r} />)}</ul>
    </Card>
  )
}

/** Earlier incidents that look like this one, with what matches and what differs. */
export function SimilarIncidentsCard({ incidentId }: { incidentId: string }) {
  const { data } = usePoll<SimilarIncidents>(() => api.similar(incidentId), 15000, `similar-${incidentId}`)
  if (!data || data.matches.length === 0) return null
  return (
    <Card title="Similar past incidents">
      <ul className="space-y-3">
        {data.matches.map((m) => (
          <li key={m.record.incident_id} className="space-y-1.5 rounded-lg border border-slate-800 bg-slate-950/40 p-3 text-xs">
            <div className="flex flex-wrap items-center gap-2 text-sm">
              <span className="font-semibold text-slate-100">{m.record.incident_id}</span>
              <Badge tone="info">similarity {Math.round(m.similarity * 100)}%</Badge>
              <Badge tone={OUTCOME_TONE[m.record.outcome] ?? 'bad'}>{m.record.outcome.replace(/_/g, ' ')}</Badge>
            </div>
            <div className="text-slate-400">
              then: root cause <b className="text-slate-200">{m.record.confirmed_root_cause ?? m.record.predicted_root_cause ?? '—'}</b> · now:
              leading candidate <b className="text-slate-200">{data.current_root_cause ?? '—'}</b>
            </div>
            {(['affected', 'error_kinds', 'edges'] as const).map((f) => (
              <div key={f} className="flex flex-wrap items-center gap-1">
                <span className="w-24 text-slate-500">{f.replace('_', ' ')}</span>
                {m.matched[f].map((x) => (
                  <span key={x} className="rounded bg-emerald-500/15 px-1.5 py-0.5 font-mono text-emerald-300">
                    = {x}
                  </span>
                ))}
                {m.only_in_past[f].map((x) => (
                  <span key={x} className="rounded bg-amber-500/15 px-1.5 py-0.5 font-mono text-amber-300">
                    only then: {x}
                  </span>
                ))}
                {m.only_in_current[f].map((x) => (
                  <span key={x} className="rounded bg-sky-500/15 px-1.5 py-0.5 font-mono text-sky-300">
                    only now: {x}
                  </span>
                ))}
              </div>
            ))}
            {m.record.actions.length > 0 && (
              <div className="flex flex-wrap items-center gap-1">
                {m.record.actions.map((a, i) => (
                  <Badge key={i} tone={RESULT_TONE[a.result]}>
                    {a.type} {a.target} → {a.result}
                  </Badge>
                ))}
              </div>
            )}
          </li>
        ))}
      </ul>
      <p className="mt-2 text-[11px] text-slate-500">{data.note}</p>
    </Card>
  )
}
