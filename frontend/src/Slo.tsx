import { CartesianGrid, Line, LineChart, ReferenceArea, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import { api, type ServiceSlo, type SloHistory, type SloStatus } from './api'
import { fmtDateTime, fmtTime, type Tone } from './format'
import { Badge, Card } from './ui'
import { usePoll } from './usePoll'

const POLL_MS = 5000
const COLORS = ['#38bdf8', '#a78bfa', '#34d399', '#fbbf24', '#f472b6', '#fb923c']

const STATE: Record<string, { label: string; tone: Tone; help: string }> = {
  ok: { label: 'meets SLO', tone: 'ok', help: 'Enough traffic and every objective is met.' },
  breach: { label: 'SLO breach', tone: 'bad', help: 'Traffic is sufficient and at least one objective is missed.' },
  no_traffic: { label: 'no traffic', tone: 'mute', help: 'No requests in the window: no verdict (this is not a success).' },
  insufficient_data: { label: 'too little data', tone: 'mute', help: 'Fewer requests than the minimum: no verdict.' },
}

const pct = (v: number | null | undefined, digits = 1) => (v == null ? '—' : `${(v * 100).toFixed(digits)}%`)
const ms = (v: number | null | undefined) => (v == null ? '—' : `${Math.round(v * 1000)} ms`)

function BudgetBar({ used }: { used: number | null }) {
  if (used == null) return <span className="text-slate-500">—</span>
  const width = Math.min(100, used * 100)
  const tone = used >= 1 ? 'bg-red-500' : used >= 0.5 ? 'bg-amber-400' : 'bg-emerald-500'
  return (
    <div className="flex items-center gap-2" title="Share of the error budget used in the budget window (above 100% = exhausted)">
      <div className="h-1.5 w-20 overflow-hidden rounded bg-slate-800">
        <div className={`h-full ${tone}`} style={{ width: `${width}%` }} />
      </div>
      <span className="text-xs tabular-nums text-slate-300">{Math.round(used * 100)}%</span>
    </div>
  )
}

function Row({ s }: { s: ServiceSlo }) {
  const st = STATE[s.state]
  const t = s.targets
  const bad = (kind: string) => s.breaches.some((b) => b.kind === kind) ? 'text-red-300 font-semibold' : 'text-slate-200'
  return (
    <tr className="border-t border-slate-800 text-sm">
      <td className="py-1.5 pr-3 font-medium text-slate-100">{s.service}</td>
      <td className="pr-3"><Badge tone={st.tone} title={st.help}>{st.label}</Badge>{s.cause === 'dependency' && <span className="ml-1 text-xs text-amber-300" title={`Probably inherited from ${s.inherited_from.join(', ')}`}>via {s.inherited_from.join(', ')}</span>}</td>
      <td className={`pr-3 tabular-nums ${bad('error_rate')} ${bad('availability')}`}>{pct(s.availability, 2)}<span className="text-xs text-slate-500"> / {pct(t.availability, 1)}</span></td>
      <td className={`pr-3 tabular-nums ${bad('error_rate')}`}>{pct(s.error_rate)}</td>
      <td className={`pr-3 tabular-nums ${bad('latency_p95')}`}>{ms(s.p95_s)}<span className="text-xs text-slate-500"> / {t.p95_latency_s != null ? ms(t.p95_latency_s) : '—'}</span></td>
      <td className="pr-3"><BudgetBar used={s.budget_consumed} /></td>
      <td className="text-xs tabular-nums text-slate-400">{Math.round(s.requests)}</td>
    </tr>
  )
}

function Timeline({ history, status }: { history: SloHistory; status: SloStatus }) {
  const services = [...new Set(history.samples.map((x) => x.service_id))]
  const byTime = new Map<number, Record<string, number | null>>()
  for (const x of history.samples) {
    const t = Math.floor(new Date(x.ts).getTime() / 1000)
    const row = byTime.get(t) ?? { t }
    row[x.service_id] = x.error_rate == null ? null : x.error_rate * 100
    byTime.set(t, row)
  }
  const rows = [...byTime.values()].sort((a, b) => (a.t as number) - (b.t as number))
  const budgetPct = status.targets ? (1 - status.targets.availability) * 100 : null
  if (rows.length < 2) return <p className="text-xs text-slate-500">The breach timeline fills in as the Monitoring Agent evaluates the objectives (every cycle).</p>
  return (
    <div className="h-52">
      <ResponsiveContainer width="100%" height="100%">
        <LineChart data={rows} margin={{ top: 8, right: 12, bottom: 0, left: -8 }}>
          <CartesianGrid stroke="#1e293b" strokeDasharray="3 3" />
          <XAxis dataKey="t" type="number" domain={['dataMin', 'dataMax']} tickFormatter={fmtTime} stroke="#64748b" fontSize={11} minTickGap={40} />
          <YAxis stroke="#64748b" fontSize={11} unit="%" domain={[0, (m: number) => Math.max(m, (budgetPct ?? 0) * 2, 1) * 1.1]} />
          <Tooltip contentStyle={{ background: '#0f172a', border: '1px solid #334155', fontSize: 12 }} labelFormatter={(v) => fmtTime(v as number)} formatter={(v) => (typeof v === 'number' ? `${v.toFixed(1)}%` : '—')} />
          {history.breaches.map((b) => (
            <ReferenceArea key={b.id} x1={Math.floor(new Date(b.started_at).getTime() / 1000)} x2={Math.floor((b.ended_at ? new Date(b.ended_at) : new Date()).getTime() / 1000)} fill="#ef4444" fillOpacity={0.12} />
          ))}
          {budgetPct != null && <ReferenceLine y={budgetPct} stroke="#f87171" strokeDasharray="4 4" label={{ value: 'error budget', fill: '#f87171', fontSize: 10, position: 'insideTopRight' }} />}
          {services.map((s, i) => (
            <Line key={s} type="monotone" dataKey={s} name={`${s} error rate`} stroke={COLORS[i % COLORS.length]} dot={false} strokeWidth={2} connectNulls />
          ))}
        </LineChart>
      </ResponsiveContainer>
    </div>
  )
}

/** SLO health of one system: availability, error rate, p95 and error budget per service, breach timeline, open breaches. */
export default function Slo({ systemId }: { systemId: string }) {
  const { data: status, error } = usePoll(() => api.systemSlo(systemId), POLL_MS, `slo-${systemId}`)
  const { data: history } = usePoll(() => api.systemSloHistory(systemId, 30), POLL_MS * 2, `slo-h-${systemId}`)
  if (error) return <Card title="Service-level objectives"><p className="text-sm text-red-300">SLO status unavailable: {error}</p></Card>
  if (!status) return null
  if (!status.configured) return <Card title="Service-level objectives"><p className="text-sm text-slate-400">This system defines no SLO (add an <span className="font-mono">slo:</span> section to its YAML).</p></Card>
  const report = status.report
  const overall = report ? ({ ok: { label: 'SLO healthy', tone: 'ok' as Tone }, breach: { label: 'SLO breach', tone: 'bad' as Tone }, no_data: { label: 'no data / no traffic', tone: 'mute' as Tone } })[report.overall] : null
  const t = status.targets
  return (
    <Card
      title="Service-level objectives"
      right={
        <div className="flex flex-wrap items-center gap-2 text-xs text-slate-400">
          {overall && <Badge tone={overall.tone}>{overall.label}</Badge>}
          <span>window {report?.window ?? status.evaluation_window} · budget {status.budget_window} · stabilization {status.stabilization_s}s</span>
        </div>
      }
    >
      {t && (
        <p className="mb-2 text-xs text-slate-400">
          Targets (configurable per system and service): availability ≥ {pct(t.availability, 1)} · p95 ≤ {t.p95_latency_s != null ? ms(t.p95_latency_s) : '—'} · at least {t.min_requests} requests for a verdict ·
          detection {status.detect ? 'on' : 'off'} · verification {status.verify ? 'on' : 'off'}
        </p>
      )}
      {status.error && <p className="mb-2 text-sm text-amber-300">Live values unavailable: {status.error}</p>}
      {report && (
        <div className="overflow-x-auto">
          <table className="w-full text-left">
            <thead className="text-xs uppercase tracking-wide text-slate-500">
              <tr><th className="pb-1 pr-3">Service</th><th className="pr-3">State</th><th className="pr-3">Availability / target</th><th className="pr-3">Error rate</th><th className="pr-3">p95 / target</th><th className="pr-3">Error budget used</th><th>Requests</th></tr>
            </thead>
            <tbody>{report.services.map((s) => <Row key={s.service} s={s} />)}</tbody>
          </table>
        </div>
      )}
      {status.open_breaches && status.open_breaches.length > 0 && (
        <div className="mt-3 flex flex-wrap gap-2 text-xs">
          {status.open_breaches.map((b) => (
            <Badge key={b.service_id} tone="bad" title={`Since ${fmtDateTime(b.started_at)}`}>{b.service_id}: breach for {Math.round(b.duration_s)} s ({b.kinds.join(', ')})</Badge>
          ))}
        </div>
      )}
      <div className="mt-3">
        <h3 className="mb-1 text-sm font-medium text-slate-300">SLO breach timeline (error rate per service; shaded = confirmed breach)</h3>
        {history && <Timeline history={history} status={status} />}
      </div>
    </Card>
  )
}
