import { BrainCircuit } from 'lucide-react'
import { api, type AnomalyStatus, type AnomalyVerdict } from './api'
import type { Tone } from './format'
import { Badge, Card } from './ui'
import { usePoll } from './usePoll'

const POLL_MS = 5000

const ms = (v: number | undefined) => (v == null ? 'not measured' : `${Math.round(v * 1000)} ms`)
const pct = (v: number | undefined) => (v == null ? 'not measured' : `${(v * 100).toFixed(1)} %`)
const clock = (epoch: number | null | undefined) => (epoch == null ? 'not yet' : new Date(epoch * 1000).toLocaleTimeString())

function mode(d: AnomalyStatus): { label: string; tone: Tone; help: string } {
  if (!d.detect) return { label: 'shadow mode', tone: 'mute', help: 'It judges every check and records the verdicts, but opens no incident (monitoring.anomaly.detect: false).' }
  if (!d.services_with_model?.length) return { label: 'learning', tone: 'info', help: 'Not enough healthy history yet to learn what normal looks like. The thresholds work as usual meanwhile.' }
  return { label: 'deciding', tone: 'ok', help: 'A lasting anomaly opens an incident like a threshold breach; Diagnosis and Verification use the same models.' }
}

/** Now against the learned limit; red once it is above. */
function Against({ now, limit, fmt }: { now: number | undefined; limit: number | undefined; fmt: (v: number | undefined) => string }) {
  const above = now != null && limit != null && now > limit
  return (
    <div className="tabular-nums">
      <span className={above ? 'font-semibold text-red-300' : 'text-slate-100'}>{fmt(now)}</span>
      <span className="text-slate-500"> / normal up to {fmt(limit)}</span>
    </div>
  )
}

function Row({ v, streak, need }: { v: AnomalyVerdict; streak: number; need: number }) {
  const lim = v.normal_up_to ?? {}
  return (
    <tr className="border-t border-slate-800/70 align-top">
      <td className="py-1.5 pr-3 font-mono text-slate-200">{v.service}</td>
      <td className="py-1.5 pr-3"><Against now={v.values.p95_latency_s} limit={lim.p95_latency_s} fmt={ms} /></td>
      <td className="py-1.5 pr-3"><Against now={v.values.error_ratio} limit={lim.error_ratio} fmt={pct} /></td>
      <td className="py-1.5 pr-3 tabular-nums text-slate-300">
        {v.values.request_rate == null ? 'not measured' : `${v.values.request_rate.toFixed(1)} req/s`}
        {v.basis && <div className="text-[11px] text-slate-500">normal learned {v.basis}</div>}
      </td>
      <td className="py-1.5">
        {v.anomalous ? (
          <Badge tone="bad" title={v.reasons.join('; ')}>
            {streak >= need ? 'lasting anomaly: incident' : `outside its normal · ${streak} of ${need} checks`}
          </Badge>
        ) : (
          <Badge tone="ok">normal</Badge>
        )}
      </td>
    </tr>
  )
}

/** The learned anomaly detection of one system: each service now, against the normal it learned from its own healthy history. */
export default function LearnedDetector({ systemId }: { systemId: string }) {
  const { data } = usePoll(() => api.systemAnomaly(systemId), POLL_MS, `anomaly-${systemId}`)
  if (!data || !data.configured) return null
  const title = 'Learned anomaly detection'
  if (!data.running) {
    return (
      <Card title={title} icon={BrainCircuit}>
        <p className="text-sm text-slate-400">Not running: {data.reason ?? 'no data'}.</p>
      </Card>
    )
  }
  const m = mode(data)
  const need = data.checks_needed ?? 1
  const verdicts = [...(data.verdicts ?? [])].sort((a, b) => a.service.localeCompare(b.service))
  const others = [
    ...Object.entries(data.no_verdict ?? {}).map(([s, why]) => ({ s, label: 'no verdict', why })),
    ...Object.entries(data.no_model ?? {}).map(([s, why]) => ({ s, label: 'learning', why })),
  ].sort((a, b) => a.s.localeCompare(b.s))
  const cfg = data.config
  return (
    <Card
      title={title}
      icon={BrainCircuit}
      help="Each service's normal is learned from this system's own healthy history, at the current load (scikit-learn: a per-service range and an Isolation Forest). It finds faults that stay below every threshold."
      right={
        <div className="flex items-center gap-2 text-xs text-slate-400">
          <Badge tone={m.tone} title={m.help}>{m.label}</Badge>
          <span>judged {clock(data.scored_at)}</span>
        </div>
      }
    >
      {verdicts.length > 0 ? (
        <div className="overflow-x-auto">
          <table className="w-full text-left text-sm">
            <thead className="text-[11px] uppercase tracking-wide text-slate-500">
              <tr>
                <th className="pb-1 pr-3 font-medium">Service</th>
                <th className="pb-1 pr-3 font-medium">p95 latency</th>
                <th className="pb-1 pr-3 font-medium">5xx share</th>
                <th className="pb-1 pr-3 font-medium">Load</th>
                <th className="pb-1 font-medium">Verdict</th>
              </tr>
            </thead>
            <tbody>
              {verdicts.map((v) => (
                <Row key={v.service} v={v} streak={data.anomalous_for_checks?.[v.service] ?? 0} need={need} />
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <p className="text-sm text-slate-400">No service judged yet{data.last_error ? `: ${data.last_error}` : ''}.</p>
      )}
      {others.length > 0 && (
        <ul className="mt-2 space-y-1 text-xs text-slate-400">
          {others.map((o) => (
            <li key={`${o.s}-${o.label}`} className="flex flex-wrap items-center gap-2">
              <span className="font-mono text-slate-300">{o.s}</span>
              <Badge tone="mute">{o.label}</Badge>
              <span>{o.why}</span>
            </li>
          ))}
        </ul>
      )}
      <p className="mt-3 text-xs text-slate-500">
        Learned from the last {cfg ? Math.round(cfg.train_lookback_s / 60) : '?'} min of healthy traffic (incidents left out), re-learned every{' '}
        {cfg ? Math.round(cfg.retrain_s / 60) : '?'} min, last {clock(data.trained_at)}. A finding must last {need} checks in a row before it opens an
        incident, so a short burst does not. The thresholds keep running next to it.
      </p>
    </Card>
  )
}
