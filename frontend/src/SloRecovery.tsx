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
const pct = (v: number | null | undefined) => (v == null ? '—' : `${(v * 100).toFixed(1)}%`)
const ms = (v: number | null | undefined) => (v == null ? '—' : `${Math.round(v * 1000)} ms`)

/** Recovery before/after: the confirmed SLO breaches of this incident, and what each verification measured afterwards. */
export default function SloRecovery({ incident }: { incident: Incident }) {
  const { data } = usePoll(() => api.incidentSlo(incident.incident_id), 5000, `incident-slo-${incident.incident_id}`)
  if (!data || (data.breaches.length === 0 && data.verifications.length === 0)) return null
  return (
    <Card title="SLO: recovery before / after">
      {data.breaches.length > 0 && (
        <div className="mb-3 space-y-1 text-xs text-slate-300">
          <div className="font-semibold uppercase tracking-wide text-slate-500">Before (confirmed breaches)</div>
          {data.breaches.map((b) => (
            <div key={b.id} className="flex flex-wrap items-center gap-2 rounded border border-slate-800 bg-slate-950/50 px-2 py-1">
              <span className="font-medium text-slate-100">{b.service_id}</span>
              <Badge tone={b.ended_at ? 'ok' : 'bad'}>{b.ended_at ? 'ended' : 'ongoing'}</Badge>
              <span>{b.kinds.join(', ')}</span>
              <span>peak error rate {pct(b.peak_error_rate)} · peak p95 {ms(b.peak_p95)}</span>
              <span className="text-slate-500">lasted {Math.round(b.duration_s)} s from {fmtDateTime(b.started_at)}</span>
              {b.inherited_from.length > 0 && <span className="text-amber-300">inherited from {b.inherited_from.join(', ')}</span>}
            </div>
          ))}
        </div>
      )}
      {data.verifications.map((v, i) => {
        const st = STATE[v.state ?? ''] ?? { label: v.state ?? 'unknown', tone: 'mute' as Tone }
        const slo = v.slo
        return (
          <div key={i} className="mb-2 space-y-1 rounded border border-slate-800 bg-slate-950/50 p-2 text-xs text-slate-300">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-semibold uppercase tracking-wide text-slate-500">After · round {v.round}{v.scope ? ` · ${v.scope}` : ''}</span>
              <Badge tone={st.tone}>{st.label}</Badge>
              {slo && <Badge tone={slo.stabilization === 'complete' ? 'ok' : 'warn'} title={`${slo.window_s}s measured of ${slo.stabilization_s}s required`}>stabilization {slo.stabilization}</Badge>}
              <span className="text-slate-500">{fmtDateTime(v.at)}</span>
            </div>
            {slo && (
              <div className="flex flex-wrap gap-x-4">
                <span>{slo.requests} verification requests ({slo.failures} failed)</span>
                <span>error rate {pct(slo.error_rate)} (limit {pct(slo.targets.max_error_rate)})</span>
                <span>p95 {ms(slo.p95_s)} (target {ms(slo.targets.p95_latency_s)})</span>
              </div>
            )}
            {slo && slo.problems.length > 0 && <ul className="list-disc pl-5 text-amber-200">{slo.problems.map((p, j) => <li key={j}>{p}</li>)}</ul>}
            {v.summary && <p className="text-slate-400">{v.summary}</p>}
          </div>
        )
      })}
    </Card>
  )
}
