import { api, type AsyncAssessment } from './api'
import { fmtTime, type Tone } from './format'
import { Badge, Card } from './ui'
import { usePoll } from './usePoll'

const POLL_MS = 5000

const STATE: Record<AsyncAssessment['state'], { label: string; tone: Tone; help: string }> = {
  healthy: { label: 'processing normally', tone: 'ok', help: 'Jobs are being worked off.' },
  busy: { label: 'busy (not a fault)', tone: 'info', help: 'Jobs are waiting, but they complete and the queue is not stuck: a burst of load.' },
  idle: { label: 'idle', tone: 'mute', help: 'No jobs in the window: nothing to judge. An idle system is not a faulty one.' },
  degraded: { label: 'degraded', tone: 'warn', help: 'Jobs are processed, but something is wrong (failing, retried, slow or a growing backlog).' },
  failed: { label: 'not processing', tone: 'bad', help: 'The worker is stopped, takes no work, or the queue is unreachable.' },
  no_data: { label: 'no data', tone: 'mute', help: 'No signal could be read: the state is unknown, not healthy.' },
}
const KIND: Record<string, string> = {
  queue_unreachable: 'queue unreachable',
  worker_stopped: 'worker stopped',
  worker_stalled: 'worker alive, no jobs taken',
  retry_loop: 'jobs failing and retried',
  jobs_failing: 'jobs failing',
  backlog_growing: 'backlog growing',
  slow_processing: 'slow processing',
}
const WORKER: Record<string, { label: string; tone: Tone }> = {
  healthy: { label: 'answers', tone: 'ok' },
  unhealthy: { label: 'unhealthy', tone: 'bad' },
  unreachable: { label: 'not running', tone: 'bad' },
  unknown: { label: 'unknown', tone: 'mute' },
}

/** A value that was not measured is shown as "not measured" (never as 0). */
const num = (v: number | null | undefined, unit = '', digits = 0) => (v == null ? 'not measured' : `${v.toFixed(digits)}${unit}`)

function Tile({ label, value, tone, hint }: { label: string; value: string; tone?: 'bad' | 'warn'; hint?: string }) {
  const color = value === 'not measured' ? 'text-slate-500' : tone === 'bad' ? 'text-red-300' : tone === 'warn' ? 'text-amber-300' : 'text-slate-100'
  return (
    <div className="rounded-lg border border-slate-800 bg-slate-950/50 px-3 py-2" title={hint}>
      <div className="text-[11px] uppercase tracking-wide text-slate-500">{label}</div>
      <div className={`mt-0.5 text-lg font-semibold tabular-nums ${color}`}>{value}</div>
    </div>
  )
}

/** Queue + worker of a system that processes jobs asynchronously. Renders nothing for systems without one. */
export default function AsyncPanel({ systemId }: { systemId: string }) {
  const { data } = usePoll(() => api.systemAsync(systemId), POLL_MS, `async-${systemId}`)
  if (!data || !data.configured) return null
  if (!data.available || !data.assessment) {
    return (
      <Card title="Job processing (queue + worker)">
        <p className="text-sm text-slate-400">Not measurable right now: {data.reason ?? 'no data'}.</p>
      </Card>
    )
  }
  const a = data.assessment
  const s = a.signals
  const st = STATE[a.state]
  const w = WORKER[s.worker_state]
  const th = data.thresholds
  const stuck = a.conditions.some((c) => c.kind === 'worker_stalled')
  return (
    <Card
      title="Job processing (queue + worker)"
      right={
        <div className="flex items-center gap-2 text-xs text-slate-400">
          <Badge tone={st.tone} title={st.help}>{st.label}</Badge>
          <span>measured {fmtTime(a.evaluated_at)} · window {data.window}</span>
        </div>
      }
    >
      <div className="grid grid-cols-2 gap-2 md:grid-cols-4 xl:grid-cols-8">
        <div className="rounded-lg border border-slate-800 bg-slate-950/50 px-3 py-2" title="The worker's own health endpoint. A running container is not proof that jobs are processed.">
          <div className="text-[11px] uppercase tracking-wide text-slate-500">Worker ({a.worker})</div>
          <div className="mt-1"><Badge tone={w.tone}>{w.label}</Badge></div>
        </div>
        <Tile label="Queue depth" value={num(s.queue_depth)} tone={s.queue_depth != null && th && s.queue_depth >= th.min_backlog ? 'warn' : undefined} hint="Jobs waiting in the queue" />
        <Tile label="Oldest pending" value={num(s.oldest_pending_age_s, ' s')} tone={stuck ? 'bad' : undefined} hint="Age of the job that has waited longest. Stuck = old AND nothing completed." />
        <Tile label="Stuck jobs" value={s.queue_depth == null ? 'not measured' : stuck ? `${s.queue_depth.toFixed(0)}` : '0'} tone={stuck ? 'bad' : undefined} hint="Waiting jobs of a worker that is alive but takes no work" />
        <Tile label="Throughput" value={s.throughput_per_s == null ? 'not measured' : `${s.throughput_per_s.toFixed(2)} /s`} hint="Jobs completed OK per second in the window" />
        <Tile label="Processing p95" value={s.duration_p95_s == null ? 'not measured' : `${Math.round(s.duration_p95_s * 1000)} ms`} hint="Duration of a job (95th percentile)" />
        <Tile label="Heartbeat age" value={num(s.heartbeat_age_s, ' s')} tone={s.heartbeat_age_s != null && th && s.heartbeat_age_s > th.heartbeat_max_age_s ? 'bad' : undefined} />
        <Tile label="Last success" value={s.last_success_age_s == null ? 'not measured' : `${Math.round(s.last_success_age_s)} s ago`} />
      </div>
      <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-slate-400">
        <span>completed {num(s.completed)}</span>
        <span>failed {num(s.failed)}</span>
        <span>retried {num(s.retried)}</span>
        <span>backlog trend {s.backlog_growth_per_min == null ? 'not measured' : `${s.backlog_growth_per_min >= 0 ? '+' : ''}${s.backlog_growth_per_min.toFixed(1)} jobs/min`}</span>
      </div>

      {a.conditions.length > 0 && (
        <div className="mt-3 space-y-1.5">
          <div className="text-xs font-semibold uppercase tracking-wide text-slate-500">Failure reason</div>
          {a.conditions.map((c) => (
            <div key={c.kind} className="flex flex-wrap items-center gap-2 rounded border border-red-500/30 bg-red-500/5 px-2 py-1 text-sm text-slate-200">
              <Badge tone="bad">{KIND[c.kind] ?? c.kind}</Badge>
              <span>{c.summary}</span>
              {c.confidence === 'inferred' && <span className="text-xs text-slate-500" title="Derived from several signals, not read off a single metric">inferred</span>}
            </div>
          ))}
        </div>
      )}
      {a.suggested_recovery.length > 0 && (
        <div className="mt-3 space-y-1">
          <div className="text-xs font-semibold uppercase tracking-wide text-slate-500">Suggested recovery (a suggestion: Safety and Risk still decide)</div>
          <ul className="list-disc space-y-0.5 pl-5 text-sm text-slate-300">
            {a.suggested_recovery.map((h) => <li key={h}>{h}</li>)}
          </ul>
        </div>
      )}
      {a.notes.length > 0 && (
        <ul className="mt-2 list-disc space-y-0.5 pl-5 text-xs text-slate-500">
          {a.notes.map((n) => <li key={n}>{n}</li>)}
        </ul>
      )}
    </Card>
  )
}
