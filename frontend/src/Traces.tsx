import { useState } from 'react'
import { api, type TraceView } from './api'
import { fmtTime } from './format'
import { Badge, Card } from './ui'
import { usePoll } from './usePoll'

const PALETTE = ['bg-sky-400', 'bg-violet-400', 'bg-emerald-400', 'bg-amber-400', 'bg-pink-400', 'bg-teal-400']

/** One request's path through the services as a waterfall: bar position = start offset, width = duration. */
function Waterfall({ trace }: { trace: TraceView }) {
  const total = Math.max(trace.duration_ms, 0.01)
  const colour = (service: string) => PALETTE[trace.services.indexOf(service) % PALETTE.length]
  return (
    <div className="space-y-1">
      {trace.spans.map((s) => (
        <div key={s.span_id} className="grid grid-cols-[minmax(120px,200px)_1fr] items-center gap-2 text-xs">
          <div className="truncate text-slate-300" title={`${s.service}: ${s.operation}`}>
            <span className="font-semibold">{s.service}</span> <span className="text-slate-500">{s.operation}</span>
          </div>
          <div className="relative h-4 rounded bg-slate-800/60">
            <div
              className={`absolute top-0 h-4 rounded ${s.error ? 'bg-red-500' : colour(s.service)} ${s.parent_id ? 'opacity-90' : ''}`}
              style={{ left: `${(s.start_ms / total) * 100}%`, width: `max(2px, ${(s.duration_ms / total) * 100}%)` }}
              title={`${s.duration_ms} ms${s.error ? ' · error' : ''}${s.http_status ? ` · HTTP ${s.http_status}` : ''}`}
            />
            <span className="absolute right-1 top-0 text-[10px] leading-4 text-slate-300">{s.duration_ms} ms</span>
          </div>
        </div>
      ))}
    </div>
  )
}

export default function Traces({ systemId, incidentId }: { systemId: string; incidentId?: string | null }) {
  const [picked, setPicked] = useState<string | null>(null)
  const [errorsOnly, setErrorsOnly] = useState(false)
  const key = `traces-${systemId}-${incidentId ?? ''}-${errorsOnly}`
  const { data, error } = usePoll(
    () => (incidentId ? api.incidentTraces(incidentId) : api.systemTraces(systemId, errorsOnly)),
    8000,
    key,
  )
  if (error) return null
  if (!data || !data.configured) return null

  const traces = data.traces
  const shown = traces.find((t) => t.trace_id === picked) ?? traces.find((t) => t.error) ?? traces[0]
  return (
    <Card
      title={incidentId ? `Traces during ${incidentId}` : 'Request traces'}
      right={
        <div className="flex items-center gap-3 text-sm">
          {!incidentId && (
            <label className="flex items-center gap-1 text-slate-400">
              <input type="checkbox" checked={errorsOnly} onChange={(e) => setErrorsOnly(e.target.checked)} /> failing only
            </label>
          )}
          <a className="text-sky-400 hover:underline" href={data.jaeger_ui_url ?? '#'} target="_blank" rel="noreferrer">
            Open Jaeger
          </a>
        </div>
      }
    >
      {!data.available ? (
        <p className="text-sm text-amber-300">{data.error ?? 'Jaeger is not reachable.'} The agents still work from logs and metrics.</p>
      ) : traces.length === 0 ? (
        <p className="text-sm text-slate-400">No traces in this window yet.</p>
      ) : (
        <div className="grid gap-4 lg:grid-cols-[minmax(240px,320px)_1fr]">
          <ul className="max-h-72 space-y-1 overflow-auto text-xs">
            {traces.slice(0, 20).map((t) => (
              <li key={t.trace_id}>
                <button
                  onClick={() => setPicked(t.trace_id)}
                  className={`w-full rounded-md border px-2 py-1.5 text-left ${
                    shown?.trace_id === t.trace_id ? 'border-sky-500/60 bg-sky-500/10' : 'border-slate-800 hover:bg-slate-800/40'
                  }`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-slate-300">{fmtTime(t.started_at)}</span>
                    {t.error ? <Badge tone="bad">error</Badge> : <Badge tone="ok">ok</Badge>}
                    <span className="text-slate-400">{Math.round(t.duration_ms)} ms</span>
                  </div>
                  <div className="truncate text-slate-500">{t.services.join(' → ')}</div>
                </button>
              </li>
            ))}
          </ul>
          {shown && (
            <div className="space-y-3">
              <div className="flex flex-wrap items-center gap-2 text-sm">
                <span className="font-mono text-xs text-slate-400">{shown.trace_id.slice(0, 16)}</span>
                <span className="text-slate-300">{shown.services.join(' → ')}</span>
                <span className="text-slate-500">
                  {shown.span_count} spans · {Math.round(shown.duration_ms)} ms
                </span>
                {shown.jaeger_url && (
                  <a className="text-sky-400 hover:underline" href={shown.jaeger_url} target="_blank" rel="noreferrer">
                    details in Jaeger
                  </a>
                )}
              </div>
              {shown.error && (
                <p className="rounded-md bg-red-500/10 px-3 py-2 text-xs text-red-300">
                  First error raised in <b>{shown.error_service}</b> by {shown.error_operation}
                  {shown.error_peer ? ` (calling ${shown.error_peer})` : ''}.
                </p>
              )}
              <Waterfall trace={shown} />
              {incidentId && data.matching && (
                <p className="text-xs text-slate-500">
                  {data.matching.length} of {traces.length} traces crossed an affected service ({data.affected_services?.join(', ')}).
                </p>
              )}
              <p className="text-[11px] text-slate-500">{data.note}</p>
            </div>
          )}
        </div>
      )}
    </Card>
  )
}
