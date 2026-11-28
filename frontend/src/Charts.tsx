import { CartesianGrid, Line, LineChart, ReferenceLine, ResponsiveContainer, Tooltip, XAxis, YAxis } from 'recharts'
import type { MetricsHistory, MonitoringConfig } from './api'
import { fmtTime } from './format'

const COLORS = ['#38bdf8', '#a78bfa', '#34d399', '#fbbf24', '#f472b6', '#fb923c']

type Row = Record<string, number | null> & { t: number }

function toRows(history: MetricsHistory, pick: 'error_rate' | 'p95_latency_s', scale: number): Row[] {
  const rows = new Map<number, Row>()
  for (const svc of history.services) {
    for (const p of svc.points) {
      const row: Row = rows.get(p.t) ?? { t: p.t }
      const v = p[pick]
      row[svc.service_id] = v == null ? null : v * scale
      rows.set(p.t, row)
    }
  }
  return [...rows.values()].sort((a, b) => a.t - b.t)
}

function Chart({
  title,
  history,
  pick,
  scale,
  unit,
  threshold,
}: {
  title: string
  history: MetricsHistory
  pick: 'error_rate' | 'p95_latency_s'
  scale: number
  unit: string
  threshold: number | null
}) {
  const rows = toRows(history, pick, scale)
  return (
    <div>
      <h3 className="mb-2 text-sm font-medium text-slate-300">{title}</h3>
      <div className="h-56">
        <ResponsiveContainer width="100%" height="100%">
          <LineChart data={rows} margin={{ top: 8, right: 12, bottom: 0, left: -8 }}>
            <CartesianGrid stroke="#1e293b" strokeDasharray="3 3" />
            <XAxis
              dataKey="t"
              type="number"
              domain={['dataMin', 'dataMax']}
              tickFormatter={fmtTime}
              stroke="#64748b"
              fontSize={11}
              minTickGap={40}
            />
            <YAxis
              stroke="#64748b"
              fontSize={11}
              domain={[0, (max: number) => Math.max(max, threshold ?? 0) * 1.1 || 1]}
              tickFormatter={(v: number) => `${unit.trim() === '%' ? Math.round(v) : Math.round(v / 10) * 10}`}
              unit={unit.trim()}
            />
            <Tooltip
              contentStyle={{ background: '#0f172a', border: '1px solid #334155', borderRadius: 8, fontSize: 12 }}
              labelFormatter={(t) => fmtTime(t as number)}
              formatter={(v) => (typeof v === 'number' ? `${Math.round(v * 100) / 100}${unit}` : '—')}
            />
            {threshold != null && (
              <ReferenceLine
                y={threshold}
                stroke="#f87171"
                strokeDasharray="5 4"
                label={{ value: 'alert threshold', fill: '#f87171', fontSize: 10, position: 'insideTopRight' }}
              />
            )}
            {history.services.map((s, i) => (
              <Line
                key={s.service_id}
                type="monotone"
                dataKey={s.service_id}
                stroke={COLORS[i % COLORS.length]}
                strokeWidth={2}
                dot={false}
                isAnimationActive={false}
                connectNulls
              />
            ))}
          </LineChart>
        </ResponsiveContainer>
      </div>
    </div>
  )
}

export default function Charts({ history, monitoring }: { history: MetricsHistory; monitoring: MonitoringConfig | null }) {
  if (!history.services.length)
    return <p className="text-sm text-slate-400">Prometheus has no request metrics for this system yet.</p>
  return (
    <div>
      <div className="grid gap-6 lg:grid-cols-2">
        <Chart
          title="Error rate (5xx responses)"
          history={history}
          pick="error_rate"
          scale={100}
          unit="%"
          threshold={monitoring ? monitoring.error_rate_threshold * 100 : null}
        />
        <Chart
          title="p95 latency"
          history={history}
          pick="p95_latency_s"
          scale={1000}
          unit=" ms"
          threshold={monitoring?.p95_latency_s != null ? monitoring.p95_latency_s * 1000 : null}
        />
      </div>
      <div className="mt-3 flex flex-wrap gap-x-4 gap-y-1 text-xs text-slate-400">
        {history.services.map((s, i) => (
          <span key={s.service_id} className="inline-flex items-center gap-1.5">
            <span className="h-2 w-2 rounded-full" style={{ background: COLORS[i % COLORS.length] }} />
            {s.service_id}
          </span>
        ))}
        <span className="ml-auto">
          last {history.minutes} min · rate window {history.window}
        </span>
      </div>
    </div>
  )
}
