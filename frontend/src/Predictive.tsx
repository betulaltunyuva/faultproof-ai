import { useMemo, useState } from 'react'
import { CartesianGrid, Line, LineChart, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import { api, type PredGroup, type PredOutcome, type PredProjection, type PredRisk, type PredServiceRisk, type PredSignal, type PredStatus, type PredWarning } from './api'
import { fmtDateTime, fmtTime, type Tone } from './format'
import { Badge, Card } from './ui'
import { usePoll } from './usePoll'

const RISK_TONE: Record<PredRisk, Tone> = { LOW: 'ok', MEDIUM: 'warn', HIGH: 'bad', UNKNOWN: 'mute' }
const STATUS_TONE: Record<PredStatus, Tone> = {
  PREDICTIVE_WARNING: 'warn',
  CONFIRMED_ANOMALY: 'bad',
  ACTUAL_INCIDENT: 'bad',
  RESOLVED_WARNING: 'ok',
  EXPIRED: 'mute',
  UNKNOWN: 'mute',
}
const OUTCOME_TEXT: Record<PredOutcome, { text: string; tone: Tone }> = {
  pending: { text: 'Outcome pending', tone: 'info' },
  materialized: { text: 'Became an incident', tone: 'bad' },
  not_materialized: { text: 'No incident (unconfirmed)', tone: 'mute' },
  not_evaluable: { text: 'Could not be evaluated', tone: 'mute' },
}
const QUALITY_TEXT: Record<string, string> = {
  ok: 'Data OK',
  missing: 'Insufficient data (not measured)',
  insufficient: 'Insufficient data',
  stale: 'Insufficient data (stale)',
  gappy: 'Insufficient data (gaps)',
  warming_up: 'Warming up',
  partial: 'Partly measured',
}
const COLORS = ['#38bdf8', '#a78bfa', '#34d399', '#fbbf24', '#f472b6', '#fb923c']

function num(v: number | null | undefined, unit = ''): string {
  if (v == null) return '—'
  const a = Math.abs(v)
  const t = a >= 1e6 ? `${(v / 1e6).toFixed(1)}M` : a >= 100 ? v.toFixed(0) : a >= 1 ? v.toFixed(2) : v.toFixed(3)
  return `${t}${unit && unit !== 'ratio' ? ` ${unit}` : ''}`
}

function Forecast({ sig }: { sig: PredSignal }) {
  const f = sig.forecast
  if (!f) return null
  const row = (p: PredProjection) => (
    <li key={p.horizon_min} className="text-xs text-slate-300">
      <span className="text-slate-400">+{p.horizon_min} min:</span>{' '}
      {p.supported ? (
        <>
          expected around {num(p.value, sig.unit)} (range {num(p.low, sig.unit)}–{num(p.high, sig.unit)})
          {p.may_reach_threshold ? <span className="text-amber-300"> · may reach its limit</span> : p.could_reach_threshold ? <span className="text-amber-200"> · could reach its limit</span> : null}
        </>
      ) : (
        <span className="text-slate-500">no forecast — {p.reason}</span>
      )}
    </li>
  )
  return (
    <div className="mt-2 rounded-md border border-slate-800 bg-slate-950/60 p-2">
      <div className="text-xs font-medium text-slate-300">Outlook for {sig.label} (expectation from the trend, not a failure time)</div>
      <ul className="mt-1 space-y-0.5">{f.projections.map(row)}</ul>
      <ul className="mt-1 list-disc pl-4 text-[11px] text-slate-500">{f.limits.map((l, i) => <li key={i}>{l}</li>)}</ul>
    </div>
  )
}

function ServiceCard({ svc }: { svc: PredServiceRisk }) {
  const [open, setOpen] = useState(svc.level === 'MEDIUM' || svc.level === 'HIGH')
  const insufficient = svc.level === 'UNKNOWN'
  return (
    <li className="rounded-lg border border-slate-800 bg-slate-950/50 p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="font-medium text-slate-100">{svc.service}</span>
        <span className="flex items-center gap-1.5">
          {svc.in_open_incident && <Badge tone="bad">incident open</Badge>}
          <Badge tone={svc.data_quality === 'ok' ? 'ok' : 'mute'}>{QUALITY_TEXT[svc.data_quality] ?? svc.data_quality}</Badge>
          <Badge tone={RISK_TONE[svc.level]}>{insufficient ? 'Insufficient data' : `Risk ${svc.level}`}</Badge>
        </span>
      </div>
      <p className="mt-1 text-xs text-slate-400">{svc.summary}</p>
      {svc.slo_risk?.approaching && (
        <p className="mt-1 text-xs text-amber-300">
          SLO limit approaching:{' '}
          {svc.slo_risk.items.map((i) => `${i.metric}${i.already_over ? ' (already over)' : i.may_reach_within_min ? ` (may reach it within ${i.may_reach_within_min} min)` : ''}`).join(', ')}
        </p>
      )}
      {svc.possible_dependency_impact.length > 0 && (
        <p className="mt-1 text-xs text-slate-400">
          Possible impact if it continues (prediction, not a recorded failure): {svc.possible_dependency_impact.join(', ')}
        </p>
      )}
      {svc.signals.length > 0 && (
        <button className="mt-2 text-xs text-sky-400 hover:underline" onClick={() => setOpen(!open)}>
          {open ? 'Hide metrics' : `Show ${svc.signals.length} metric(s)`}
        </button>
      )}
      {open && (
        <div className="mt-2 overflow-x-auto">
          <table className="w-full text-left text-xs">
            <thead className="text-slate-500">
              <tr>
                <th className="py-1 pr-3">Metric</th>
                <th className="pr-3">Now</th>
                <th className="pr-3">Normal</th>
                <th className="pr-3">Trend / min</th>
                <th className="pr-3">Limit</th>
                <th className="pr-3">Data</th>
                <th>Risk</th>
              </tr>
            </thead>
            <tbody>
              {svc.signals.map((s) => (
                <tr key={s.metric} className="border-t border-slate-800 align-top text-slate-300">
                  <td className="py-1 pr-3">{s.label}</td>
                  <td className="pr-3">{s.quality.state === 'ok' ? num(s.current, s.unit) : '—'}</td>
                  <td className="pr-3">{s.baseline ? num(s.baseline.median, s.unit) : '—'}</td>
                  <td className="pr-3">{s.trend ? num(s.trend.slope_per_min) : '—'}</td>
                  <td className="pr-3">{s.threshold != null ? `${num(s.threshold, s.unit)}${s.proximity != null ? ` (${Math.round(s.proximity * 100)}% used)` : ''}` : 'no limit'}</td>
                  <td className="pr-3">{s.quality.state === 'ok' ? `${s.quality.samples} samples` : <span className="text-slate-500">{QUALITY_TEXT[s.quality.state]}</span>}</td>
                  <td>
                    <Badge tone={RISK_TONE[s.risk]}>{s.risk === 'UNKNOWN' ? 'Insufficient data' : s.risk}</Badge>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {svc.signals.filter((s) => s.degrading).map((s) => (
            <div key={s.metric} className="mt-2">
              <ul className="list-disc pl-4 text-xs text-slate-300">{s.reasons.map((r, i) => <li key={i}>{r}</li>)}</ul>
              {s.observed_breach && <p className="text-xs text-red-300">Observed now (not a forecast): the limit is crossed. The Monitoring Agent decides whether this becomes an incident.</p>}
              <Forecast sig={s} />
            </div>
          ))}
          {svc.signals.some((s) => s.missing.length > 0) && (
            <p className="mt-2 text-[11px] text-slate-500">Missing evidence: {svc.signals.flatMap((s) => s.missing).slice(0, 4).join(' · ')}</p>
          )}
        </div>
      )}
    </li>
  )
}

const GROUP_TITLE: Record<string, string> = {
  single_service: 'Single service',
  dependency_propagation: 'Possible dependency propagation',
  multiple_independent: 'Several independent early warnings',
  same_metric_multiple_services: 'Same metric in several services',
  correlation_only: 'Correlation only',
  queue_worker: 'Queue and worker',
}

function Groups({ groups }: { groups: PredGroup[] }) {
  if (!groups.length) return <p className="text-sm text-slate-400">No early degradation in more than one place.</p>
  return (
    <ul className="space-y-2">
      {groups.map((g, i) => (
        <li key={i} className="rounded-lg border border-slate-800 bg-slate-950/50 p-3 text-sm">
          <div className="flex items-center justify-between gap-2">
            <span className="font-medium text-slate-200">{GROUP_TITLE[g.kind] ?? g.kind}</span>
            <Badge tone={g.corroborated ? 'warn' : 'mute'}>{g.corroborated ? 'corroborated' : 'not corroborated'}</Badge>
          </div>
          <p className="mt-1 text-xs text-slate-400">{g.summary}</p>
          <p className="mt-1 text-[11px] text-slate-500">
            {g.services.join(', ')} · {g.metrics.join(', ')}
            {g.origin_candidates.length > 0 && ` · possible origin: ${g.origin_candidates.join(', ')}`}
          </p>
        </li>
      ))}
    </ul>
  )
}

function SeriesChart({ systemId }: { systemId: string }) {
  const [minutes, setMinutes] = useState(15)
  const { data, error } = usePoll(() => api.predictiveSeries(systemId, minutes), 15000, `pser:${systemId}:${minutes}`)
  const [pick, setPick] = useState<string>('')
  const measured = useMemo(() => (data?.series ?? []).filter((s) => s.points.length > 0), [data])
  const metrics = useMemo(() => [...new Map(measured.map((s) => [s.metric, s.label])).entries()], [measured])
  const metric = metrics.some(([m]) => m === pick) ? pick : (metrics[0]?.[0] ?? '')
  const chosen = measured.filter((s) => s.metric === metric)
  const rows = useMemo(() => {
    const byT = new Map<number, Record<string, number>>()
    for (const s of chosen) for (const [t, v] of s.points) byT.set(t, { ...(byT.get(t) ?? { t }), [s.service]: v })
    return [...byT.values()].sort((a, b) => a.t - b.t)
  }, [chosen])
  const notMeasured = (data?.series ?? []).filter((s) => s.points.length === 0)
  return (
    <Card
      title="Measured metric history"
      right={
        <div className="flex items-center gap-2 text-xs">
          <select value={metric} onChange={(e) => setPick(e.target.value)} className="rounded-md border border-slate-700 bg-slate-950 px-2 py-1 text-slate-200">
            {metrics.map(([m, l]) => <option key={m} value={m}>{l}</option>)}
          </select>
          <select value={minutes} onChange={(e) => setMinutes(Number(e.target.value))} className="rounded-md border border-slate-700 bg-slate-950 px-2 py-1 text-slate-200">
            {[15, 30, 60].map((m) => <option key={m} value={m}>{m} min</option>)}
          </select>
        </div>
      }
    >
      {error && <p className="text-sm text-red-300">{error}</p>}
      {data && data.available === false && <p className="text-sm text-amber-300">Prometheus could not be read: {data.reason}. Nothing is shown rather than an invented value.</p>}
      {data && data.available !== false && !chosen.length && <p className="text-sm text-slate-400">Insufficient data: Prometheus returned no samples for these metrics.</p>}
      {chosen.length > 0 && (
        <div className="h-56">
          <ResponsiveContainer width="100%" height="100%">
            <LineChart data={rows} margin={{ top: 8, right: 12, bottom: 0, left: 0 }}>
              <CartesianGrid stroke="#1e293b" strokeDasharray="3 3" />
              <XAxis dataKey="t" type="number" domain={['dataMin', 'dataMax']} tickFormatter={(t) => fmtTime(t as number)} stroke="#64748b" fontSize={11} />
              <YAxis stroke="#64748b" fontSize={11} width={52} tickFormatter={(v) => num(v as number)} />
              <Tooltip contentStyle={{ background: '#0f172a', border: '1px solid #334155', borderRadius: 8, fontSize: 12 }} labelFormatter={(t) => fmtTime(t as number)} formatter={(v) => (typeof v === 'number' ? num(v, chosen[0].unit) : '—')} />
              {chosen[0].threshold != null && <ReferenceLine y={chosen[0].threshold} stroke="#f87171" strokeDasharray="5 4" label={{ value: 'limit', fill: '#f87171', fontSize: 10, position: 'insideTopRight' }} />}
              {chosen.map((s, i) => <Line key={s.service} type="monotone" dataKey={s.service} stroke={COLORS[i % COLORS.length]} strokeWidth={2} dot={false} isAnimationActive={false} />)}
            </LineChart>
          </ResponsiveContainer>
        </div>
      )}
      <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-slate-400">
        {chosen.map((s, i) => (
          <span key={s.service} className="inline-flex items-center gap-1.5">
            <span className="h-2 w-2 rounded-full" style={{ background: COLORS[i % COLORS.length] }} />
            {s.service}
          </span>
        ))}
      </div>
      {notMeasured.length > 0 && (
        <p className="mt-2 text-[11px] text-slate-500">
          Not measured by this system: {[...new Set(notMeasured.map((s) => `${s.service}/${s.label}`))].slice(0, 8).join(', ')}
        </p>
      )}
    </Card>
  )
}

function WarningRow({ w }: { w: PredWarning }) {
  const out = OUTCOME_TEXT[w.outcome]
  return (
    <li className="rounded-lg border border-slate-800 bg-slate-950/50 p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="text-sm font-medium text-slate-100">
          {w.warning_id} · {w.service_id} · {w.evidence.signal?.label ?? w.metric}
        </span>
        <span className="flex items-center gap-1.5">
          <Badge tone={RISK_TONE[w.risk_level]}>{w.risk_level}</Badge>
          <Badge tone={STATUS_TONE[w.status]}>{w.status.replace(/_/g, ' ')}</Badge>
        </span>
      </div>
      <p className="mt-1 text-xs text-slate-400">{w.status_reason}</p>
      <ul className="mt-1 list-disc pl-4 text-xs text-slate-300">{(w.evidence.signal?.reasons ?? []).slice(0, 3).map((r, i) => <li key={i}>{r}</li>)}</ul>
      <div className="mt-1 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-slate-500">
        <span>raised {fmtDateTime(w.created_at)}</span>
        <span>horizon {Math.round(w.horizon_s / 60)} min (until {fmtTime(w.expires_at)})</span>
        <span>{w.updates} update(s)</span>
        {w.suppressed > 0 && <span>{w.suppressed} repeat(s) suppressed by cooldown</span>}
        <Badge tone={out.tone} title={w.outcome_reason}>{out.text}</Badge>
        {w.linked_incident_id && <span className="text-red-300">→ incident {w.linked_incident_id} ({w.link_relation})</span>}
      </div>
      {w.outcome !== 'pending' && <p className="mt-1 text-[11px] text-slate-500">{w.outcome_reason}</p>}
      {w.missing.length > 0 && <p className="mt-1 text-[11px] text-slate-500">Missing evidence: {w.missing.slice(0, 3).join(' · ')}</p>}
    </li>
  )
}

/** Predictive Intelligence: early warnings from measured trends. They are predictions, not incidents; nothing here starts a recovery. */
export default function Predictive() {
  const { data: systems } = usePoll(api.systems, 30000, 'systems')
  const [chosen, setChosen] = useState<string | null>(null)
  const systemId = chosen ?? systems?.[0]?.system_id ?? null
  const live = usePoll(systemId ? () => api.predictiveLive(systemId) : null, 10000, `plive:${systemId}`)
  const warnings = usePoll(systemId ? () => api.predictiveWarnings(systemId) : null, 10000, `pwarn:${systemId}`)
  const summary = usePoll(systemId ? () => api.predictiveSummary(systemId) : null, 20000, `psum:${systemId}`)
  const [filter, setFilter] = useState<'active' | 'incident' | 'closed'>('active')

  const a = live.data?.assessment
  const active = (warnings.data ?? []).filter((w) => ['PREDICTIVE_WARNING', 'CONFIRMED_ANOMALY', 'UNKNOWN'].includes(w.status))
  const shown = (warnings.data ?? []).filter((w) =>
    filter === 'active' ? active.includes(w) : filter === 'incident' ? w.status === 'ACTUAL_INCIDENT' : ['RESOLVED_WARNING', 'EXPIRED'].includes(w.status),
  )

  return (
    <div className="space-y-4">
      <Card
        title="Predictive intelligence"
        right={
          systems && systems.length > 1 ? (
            <select value={systemId ?? ''} onChange={(e) => setChosen(e.target.value)} className="rounded-md border border-slate-700 bg-slate-950 px-2 py-1 text-sm text-slate-200">
              {systems.map((s) => <option key={s.system_id} value={s.system_id}>{s.name}</option>)}
            </select>
          ) : undefined
        }
      >
        <p className="text-xs text-slate-400">
          Early warnings are read from the measured history of the metrics. A warning is a risk indication, <strong>not an incident</strong> and not a probability of failure, and no
          recovery is started because of it. If a failure is confirmed, the normal Diagnosis → Planning → Safety → Approval → Recovery → Verification chain applies.
        </p>
        {live.error && <p className="mt-2 text-sm text-red-300">The backend cannot be reached: {live.error}</p>}
        {live.data && !live.data.configured && <p className="mt-2 text-sm text-slate-400">Predictive detection is not enabled for this system (no <code>predictive:</code> section).</p>}
        {live.data?.configured && live.data.available === false && (
          <p className="mt-2 text-sm text-amber-300">The metric history cannot be read ({live.data.reason ?? a?.unavailable}). Risk is shown as insufficient data, and no warning is cleared because of it.</p>
        )}
        {summary.data && summary.data.total > 0 && (
          <p className="mt-2 text-xs text-slate-500">
            Stored warnings: {summary.data.total} · became incidents {summary.data.by_outcome.materialized ?? 0} · unconfirmed {summary.data.by_outcome.not_materialized ?? 0} · not evaluable{' '}
            {summary.data.by_outcome.not_evaluable ?? 0} · pending {summary.data.by_outcome.pending ?? 0}. Counts only; prediction accuracy is not claimed here.
          </p>
        )}
      </Card>

      {a && (
        <>
          <Card title="Risk per service" right={<span className="text-xs text-slate-500">as of {fmtDateTime(a.as_of)}</span>}>
            <ul className="space-y-2">{a.services.map((s) => <ServiceCard key={s.service} svc={s} />)}</ul>
            {a.suggestions.length > 0 && (
              <div className="mt-3 rounded-lg border border-slate-800 bg-slate-950/50 p-3">
                <div className="text-xs font-medium text-slate-300">Safe next steps (read-only, for a person)</div>
                <ul className="mt-1 list-disc pl-4 text-xs text-slate-400">{a.suggestions.map((s, i) => <li key={i}>{s}</li>)}</ul>
              </div>
            )}
          </Card>
          <Card title="Multi-service view"><Groups groups={a.groups} /></Card>
        </>
      )}

      {systemId && live.data?.configured && <SeriesChart systemId={systemId} />}

      <Card
        title="Early warnings"
        right={
          <div className="flex gap-1 text-xs">
            {([['active', `Active (${active.length})`], ['incident', 'Became incidents'], ['closed', 'Closed / unconfirmed']] as const).map(([id, label]) => (
              <button key={id} onClick={() => setFilter(id)} className={`rounded-md px-2 py-1 ${filter === id ? 'bg-sky-500/20 text-sky-300' : 'text-slate-400 hover:text-slate-200'}`}>{label}</button>
            ))}
          </div>
        }
      >
        {!shown.length ? <p className="text-sm text-slate-400">No warnings in this view.</p> : <ul className="space-y-2">{shown.map((w) => <WarningRow key={w.warning_id} w={w} />)}</ul>}
      </Card>
    </div>
  )
}
