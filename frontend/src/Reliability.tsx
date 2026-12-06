import { api, type ComponentState } from './api'
import { fmtDateTime, type Tone } from './format'
import { Badge, Card } from './ui'
import { usePoll } from './usePoll'

const TONE: Record<ComponentState, Tone> = { HEALTHY: 'ok', DEGRADED: 'warn', UNAVAILABLE: 'bad', UNKNOWN: 'mute' }
const BREAKER_TONE: Record<string, Tone> = { closed: 'ok', half_open: 'warn', open: 'bad' }

const show = (n: number | null | undefined) => (n === null || n === undefined ? 'UNKNOWN' : String(n))

function Stat({ label, value, warn }: { label: string; value: string; warn?: boolean }) {
  return (
    <div className="rounded-lg border border-slate-800 bg-slate-950/50 px-3 py-2">
      <div className="text-xs text-slate-500">{label}</div>
      <div className={`text-lg font-semibold ${warn ? 'text-amber-300' : 'text-slate-100'}`}>{value}</div>
    </div>
  )
}

/** The platform's own operational health. Anything that cannot be observed is shown as UNKNOWN, never as healthy. */
export default function Reliability() {
  const { data, error } = usePoll(() => api.reliabilityHealth(), 5000, 'reliability')
  if (error) {
    return (
      <Card title="Operational health">
        <p className="text-sm text-red-300">The backend cannot be reached, so its health is UNKNOWN: {error}</p>
      </Card>
    )
  }
  if (!data) return <p className="text-sm text-slate-400">Loading…</p>
  const breakers = Object.values(data.breakers)
  return (
    <div className="space-y-4">
      <Card title="Operational health" right={<Badge tone={TONE[data.overall]}>{data.overall}</Badge>}>
        {data.degraded_mode.active ? (
          <div className="mb-3 rounded-lg border border-amber-500/30 bg-amber-500/10 p-3 text-sm text-amber-200">
            <strong>Degraded mode.</strong>
            <ul className="mt-1 list-disc pl-5">
              {data.degraded_mode.reasons.map((r, i) => (
                <li key={i}>
                  {r.component}: {r.effect}
                </li>
              ))}
            </ul>
          </div>
        ) : (
          <p className="mb-3 text-xs text-slate-500">Degraded mode is not active.</p>
        )}
        <ul className="grid gap-2 sm:grid-cols-2">
          {data.components.map((c) => (
            <li key={c.id} className="rounded-lg border border-slate-800 bg-slate-950/50 p-3">
              <div className="flex items-center justify-between gap-2">
                <span className="text-sm font-medium text-slate-200">{c.label}</span>
                <Badge tone={TONE[c.state]}>{c.state}</Badge>
              </div>
              <p className="mt-1 text-xs text-slate-400">{c.detail}</p>
            </li>
          ))}
        </ul>
        <p className="mt-2 text-xs text-slate-500">Checked {fmtDateTime(data.generated_at)}</p>
      </Card>

      <Card title="Work in progress">
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-5">
          <Stat label="Running tasks" value={show(data.running_tasks)} />
          <Stat label="Stuck tasks" value={show(data.stuck_tasks)} warn={!!data.stuck_tasks} />
          <Stat label="Pending approvals" value={show(data.pending_approvals)} />
          <Stat label="Reconciliation required" value={show(data.reconciliation_required)} warn={!!data.reconciliation_required} />
          <Stat label="Timed out (total)" value={show(data.timed_out_total)} />
        </div>
        {data.admission ? (
          <p className="mt-3 text-xs text-slate-400">
            Analyses: {data.admission.running}/{data.admission.max_concurrent} running, {data.admission.deferred.length}/{data.admission.max_queue} waiting; deferred in total {data.admission.deferred_total}, rejected {data.admission.rejected_total}.
          </p>
        ) : (
          <p className="mt-3 text-xs text-slate-500">Admission control: UNKNOWN.</p>
        )}
      </Card>

      <Card title="Circuit breakers">
        {breakers.length === 0 ? (
          <p className="text-xs text-slate-500">No dependency has been called yet in this process.</p>
        ) : (
          <ul className="space-y-1 text-xs">
            {breakers.map((b) => (
              <li key={b.name} className="flex flex-wrap items-center gap-2 rounded border border-slate-800 bg-slate-950/50 px-2 py-1">
                <span className="font-medium text-slate-200">{b.name}</span>
                <Badge tone={BREAKER_TONE[b.state] ?? 'mute'}>{b.state.replace('_', ' ')}</Badge>
                <span className="text-slate-500">failures in a row: {b.consecutive_failures}</span>
                <span className="text-slate-500">opened ×{b.times_opened}</span>
                {b.retry_in_s !== null && <span className="text-slate-500">next trial in {b.retry_in_s}s</span>}
                <span className="text-slate-500">last success: {b.last_ok_at ? fmtDateTime(b.last_ok_at) : 'never in this process'}</span>
              </li>
            ))}
          </ul>
        )}
      </Card>

      <Card title="Recent recovery and restart events">
        {data.recent_events.length === 0 ? (
          <p className="text-xs text-slate-500">No events recorded.</p>
        ) : (
          <ul className="space-y-1 text-xs">
            {data.recent_events.map((e, i) => (
              <li key={i} className="flex flex-wrap gap-2 rounded border border-slate-800 bg-slate-950/50 px-2 py-1">
                <span className="text-slate-500">{fmtDateTime(e.at)}</span>
                <span className="font-mono text-sky-300">{e.kind}</span>
                {e.incident_id && <span className="text-slate-400">{e.incident_id}</span>}
                <span className="text-slate-300">{e.detail}</span>
              </li>
            ))}
          </ul>
        )}
      </Card>
    </div>
  )
}
