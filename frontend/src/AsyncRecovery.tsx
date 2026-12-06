import type { Incident } from './api'
import { api } from './api'
import { fmtDateTime, type Tone } from './format'
import { Badge, Card } from './ui'
import { usePoll } from './usePoll'

const STATE: Record<string, { label: string; tone: Tone }> = {
  FULLY_RECOVERED: { label: 'fully recovered', tone: 'ok' },
  PARTIALLY_RECOVERED: { label: 'partially recovered', tone: 'warn' },
  SLO_DEGRADED: { label: 'SLO degraded', tone: 'warn' },
  FAILED: { label: 'failed', tone: 'bad' },
  INCONCLUSIVE: { label: 'inconclusive', tone: 'mute' },
}

/** What the queue/worker looked like when this incident was diagnosed, and what the synthetic test jobs showed after each recovery. */
export default function AsyncRecovery({ incident }: { incident: Incident }) {
  const { data } = usePoll(() => api.incidentAsync(incident.incident_id), 5000, `incident-async-${incident.incident_id}`)
  if (!data || (!data.at_diagnosis && data.verifications.length === 0)) return null
  const d = data.at_diagnosis
  return (
    <Card title="Job processing: diagnosis and verification">
      {d && (
        <div className="mb-3 space-y-1 text-xs text-slate-300">
          <div className="font-semibold uppercase tracking-wide text-slate-500">At diagnosis</div>
          <div className="flex flex-wrap gap-x-4 gap-y-1">
            <span>state {d.state.replace('_', ' ')}</span>
            <span>queue depth {d.signals.queue_depth ?? 'not measured'}</span>
            <span>oldest pending {d.signals.oldest_pending_age_s == null ? 'not measured' : `${Math.round(d.signals.oldest_pending_age_s)} s`}</span>
            <span>worker {d.signals.worker_state}</span>
          </div>
          {d.conditions.map((c) => <div key={c.kind} className="rounded border border-slate-800 bg-slate-950/50 px-2 py-1">{c.summary}</div>)}
        </div>
      )}
      {data.verifications.map((v, i) => {
        const st = STATE[v.state ?? ''] ?? { label: v.state ?? 'unknown', tone: 'mute' as Tone }
        const c = v.async_check
        return (
          <div key={i} className="mb-2 space-y-1 rounded border border-slate-800 bg-slate-950/50 p-2 text-xs text-slate-300">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-semibold uppercase tracking-wide text-slate-500">Round {v.round}</span>
              <Badge tone={st.tone}>{st.label}</Badge>
              <span className="text-slate-500">{fmtDateTime(v.at)}</span>
            </div>
            <div>{c.summary}</div>
            <div className="flex flex-wrap gap-x-4 gap-y-1">
              {c.jobs.map((j) => (
                <span key={j.index} className={j.done ? 'text-emerald-300' : 'text-red-300'}>
                  job {j.index}: {j.done ? `done in ${j.wait_s?.toFixed(2)} s` : j.failed ? 'failed' : j.error ?? `not completed (${j.status ?? 'no status'})`}
                  {j.queued_seen ? ' · queued ✓' : ''}
                </span>
              ))}
              <span>queue {c.queue_depth_before ?? '—'} → {c.queue_depth_after ?? '—'} ({c.backlog_trend.replace('_', ' ')})</span>
            </div>
          </div>
        )
      })}
    </Card>
  )
}
