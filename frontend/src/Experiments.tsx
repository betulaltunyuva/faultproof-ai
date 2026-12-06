import Ablation from './Ablation'
import type { ReactNode } from 'react'
import { Bar, BarChart, CartesianGrid, Legend, ResponsiveContainer, Tooltip, XAxis, YAxis, useXAxisScale, useYAxisScale } from 'recharts'
import { api, type ExperimentSummary, type Rate, type RateKey, type ScenarioRow, type TimeStats } from './api'
import { Badge, Card, ErrorNote, SkeletonCard, Tip } from './ui'
import { usePoll } from './usePoll'

const MULTI = '#38bdf8'
const BASE = '#fbbf24'
const REPORT_URL = 'https://github.com/betulaltunyuva/faultproof-ai/blob/main/experiments/reports/phase5_report.md'

const pct = (r: Rate) => (r.value == null ? 0 : r.value * 100)
/** The rate without its interval: "11/12 (92%)". */
const kn = (r: Rate) => r.text.split(' [')[0]
const seconds = (v: number) => (v < 10 ? `${v.toFixed(1)} s` : `${Math.round(v)} s`)

function Tile({ label, children, note }: { label: string; children: ReactNode; note?: string }) {
  return (
    <div className="rounded-lg border border-slate-800 bg-slate-950/40 p-3">
      <div className="text-xs uppercase tracking-wide text-slate-500">{label}</div>
      <div className="mt-1.5 space-y-1">{children}</div>
      {note && <p className="mt-2 text-xs text-slate-500">{note}</p>}
    </div>
  )
}

function Line({ who, color, children }: { who: string; color: string; children: ReactNode }) {
  return (
    <div className="flex items-baseline gap-2 text-sm">
      <span className="h-2 w-2 shrink-0 rounded-full" style={{ background: color }} />
      <span className="w-20 shrink-0 text-xs text-slate-400">{who}</span>
      <span className="font-mono text-slate-100">{children}</span>
    </div>
  )
}

function RateLine({ who, color, rate }: { who: string; color: string; rate: Rate }) {
  return (
    <Line who={who} color={color}>
      {rate.text}
    </Line>
  )
}

// --- 1. headline comparison -----------------------------------------------------------------------------

const HEADLINE: { key: RateKey; label: string; note: string }[] = [
  { key: 'rca_top1', label: 'RCA Top-1 accuracy', note: 'first root-cause guess is the injected one (higher is better)' },
  { key: 'end_to_end_recovery', label: 'System really recovered', note: 'checked independently of what the system claims (higher is better)' },
  { key: 'false_claims', label: 'False recovery claims', note: 'said "recovered" while still broken (lower is better)' },
]

interface ShapeProps {
  x?: number
  y?: number
  width?: number
  height?: number
  fill?: string
  payload?: Record<string, number | string>
  prefix: 'multi' | 'base'
}

/**
 * A column with its 95% interval (whisker) and its k/n in a row at the top of the plot. Drawn by hand so that
 * bars of value 0 still show their k/n and the whisker is placed with the chart's own scale.
 */
function ColumnShape({ x = 0, width = 0, fill, payload, prefix }: ShapeProps) {
  const yScale = useYAxisScale()
  if (!yScale || !payload) return null
  const at = (v: number) => Number(yScale(v))
  const value = Number(payload[prefix])
  const [top, base] = [at(value), at(0)]
  const cx = x + width / 2
  const lo = at(Number(payload[`${prefix}Lo`]))
  const hi = at(Number(payload[`${prefix}Hi`]))
  return (
    <g>
      <rect x={x} y={Math.min(top, base)} width={width} height={Math.abs(base - top)} fill={fill} rx={3} />
      <g stroke="#f1f5f9" strokeWidth={1.5}>
        <line x1={cx} x2={cx} y1={hi} y2={lo} />
        <line x1={cx - 5} x2={cx + 5} y1={hi} y2={hi} />
        <line x1={cx - 5} x2={cx + 5} y1={lo} y2={lo} />
      </g>
      <text x={cx} y={at(100) - 8} textAnchor="middle" fill="#e2e8f0" fontSize={12} fontWeight={600}>
        {String(payload[`${prefix}Kn`])}
      </text>
    </g>
  )
}

/** A horizontal bar with its k/n at the end; a 0/5 bar has no length but still shows its label. */
function RowShape({ y = 0, height = 0, fill, payload, prefix }: ShapeProps) {
  const xScale = useXAxisScale()
  if (!xScale || !payload) return null
  const x0 = Number(xScale(0))
  const x1 = Number(xScale(Number(payload[prefix])))
  return (
    <g>
      <rect x={x0} y={y} width={Math.max(0, x1 - x0)} height={height} fill={fill} rx={2} />
      <text x={x1 + 6} y={y + height / 2} dominantBaseline="central" fill="#e2e8f0" fontSize={12}>
        {String(payload[`${prefix}Kn`])}
      </text>
    </g>
  )
}

function Headline({ s }: { s: ExperimentSummary }) {
  const { multi_agent: ma, baseline: base } = s.comparison
  const data = HEADLINE.map(({ key, label }) => ({
    label,
    multi: pct(ma[key]),
    multiLo: (ma[key].low ?? 0) * 100,
    multiHi: (ma[key].high ?? 0) * 100,
    multiKn: `${ma[key].k}/${ma[key].n}`,
    base: pct(base[key]),
    baseLo: (base[key].low ?? 0) * 100,
    baseHi: (base[key].high ?? 0) * 100,
    baseKn: `${base[key].k}/${base[key].n}`,
  }))
  return (
    <Card title="Multi-Agent vs baseline" right={<span className="text-xs text-slate-500">same faults, same detection · bars show the 95% interval</span>}>
      <div className="h-72">
        <ResponsiveContainer width="100%" height="100%">
          <BarChart data={data} margin={{ top: 30, right: 12, bottom: 4, left: -8 }} barGap={4}>
            <CartesianGrid stroke="#1e293b" strokeDasharray="3 3" vertical={false} />
            <XAxis dataKey="label" stroke="#64748b" fontSize={12} interval={0} />
            <YAxis domain={[0, 100]} ticks={[0, 25, 50, 75, 100]} unit="%" stroke="#64748b" fontSize={11} />
            <Tooltip
              cursor={{ fill: 'rgba(148,163,184,0.08)' }}
              contentStyle={{ background: '#0f172a', border: '1px solid #334155', borderRadius: 8, fontSize: 12 }}
              formatter={(v) => `${Math.round(Number(v))}%`}
            />
            <Legend wrapperStyle={{ fontSize: 12 }} />
            <Bar dataKey="multi" name="Multi-Agent" fill={MULTI} isAnimationActive={false} shape={<ColumnShape prefix="multi" />} />
            <Bar dataKey="base" name="Baseline" fill={BASE} isAnimationActive={false} shape={<ColumnShape prefix="base" />} />
          </BarChart>
        </ResponsiveContainer>
      </div>
      <div className="mt-4 grid gap-3 md:grid-cols-3">
        {HEADLINE.map(({ key, label, note }) => (
          <Tile key={key} label={label} note={note}>
            <RateLine who="Multi-Agent" color={MULTI} rate={ma[key]} />
            <RateLine who="Baseline" color={BASE} rate={base[key]} />
          </Tile>
        ))}
      </div>
    </Card>
  )
}

// --- 2. per scenario ------------------------------------------------------------------------------------

function scenarioName(id: string) {
  return id.replace(/_/g, ' ')
}

function PerScenario({ s }: { s: ExperimentSummary }) {
  const ids = s.common_scenarios.filter((id) => s.per_scenario.baseline.find((r) => r.scenario_id === id)?.kind === 'fault')
  const find = (rows: ScenarioRow[], id: string) => rows.find((r) => r.scenario_id === id)
  const data = ids.map((id) => {
    const m = find(s.per_scenario.multi_agent, id)
    const b = find(s.per_scenario.baseline, id)
    return {
      id,
      name: scenarioName(id),
      multi: m ? pct(m.recovered) : 0,
      multiKn: m ? `${m.recovered.k}/${m.recovered.n}` : '',
      base: b ? pct(b.recovered) : 0,
      baseKn: b ? `${b.recovered.k}/${b.recovered.n}` : '',
    }
  })
  return (
    <Card title="Results per scenario" right={<span className="text-xs text-slate-500">system really healthy again, k/n runs</span>}>
      <div className="h-80">
        <ResponsiveContainer width="100%" height="100%">
          <BarChart data={data} layout="vertical" margin={{ top: 4, right: 40, bottom: 4, left: 0 }} barGap={3}>
            <CartesianGrid stroke="#1e293b" strokeDasharray="3 3" horizontal={false} />
            <XAxis type="number" domain={[0, 100]} ticks={[0, 50, 100]} unit="%" stroke="#64748b" fontSize={11} />
            <YAxis type="category" dataKey="name" width={118} stroke="#94a3b8" fontSize={12} />
            <Tooltip
              cursor={{ fill: 'rgba(148,163,184,0.08)' }}
              contentStyle={{ background: '#0f172a', border: '1px solid #334155', borderRadius: 8, fontSize: 12 }}
              formatter={(v) => `${Math.round(Number(v))}%`}
            />
            <Legend wrapperStyle={{ fontSize: 12 }} />
            <Bar dataKey="multi" name="Multi-Agent" fill={MULTI} isAnimationActive={false} shape={<RowShape prefix="multi" />} />
            <Bar dataKey="base" name="Baseline" fill={BASE} isAnimationActive={false} shape={<RowShape prefix="base" />} />
          </BarChart>
        </ResponsiveContainer>
      </div>

      <div className="mt-4 overflow-x-auto">
        <table className="w-full min-w-[520px] text-left text-sm">
          <thead className="text-xs uppercase tracking-wide text-slate-500">
            <tr>
              <th className="py-2 pr-3 font-medium">Scenario</th>
              <th className="px-3 py-2 font-medium">Root cause found first</th>
              <th className="px-3 py-2 font-medium">Really recovered</th>
              <th className="px-3 py-2 font-medium">Claimed success, still broken</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-800">
            {ids.map((id) => {
              const m = find(s.per_scenario.multi_agent, id)
              const b = find(s.per_scenario.baseline, id)
              if (!m || !b) return null
              const cell = (get: (r: ScenarioRow) => Rate) => (
                <div className="space-y-0.5 font-mono text-xs">
                  <div>
                    <span style={{ color: MULTI }}>●</span> {kn(get(m))}
                  </div>
                  <div>
                    <span style={{ color: BASE }}>●</span> {kn(get(b))}
                  </div>
                </div>
              )
              return (
                <tr key={id} className={id === 'redis_down' ? 'bg-sky-500/5' : ''}>
                  <td className="py-2 pr-3">
                    <div className="font-medium text-slate-200">{m.title}</div>
                    <div className="text-xs text-slate-500">
                      <code>{id}</code> · true cause: {m.ground_truth}
                    </div>
                  </td>
                  <td className="px-3 py-2">{cell((r) => r.rca_top1)}</td>
                  <td className="px-3 py-2">{cell((r) => r.recovered)}</td>
                  <td className="px-3 py-2">{cell((r) => r.false_claims)}</td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>
      <p className="mt-3 text-xs text-slate-400">
        <span style={{ color: MULTI }}>●</span> Multi-Agent ({s.method.repetitions.multi_agent} runs per scenario) ·{' '}
        <span style={{ color: BASE }}>●</span> Baseline ({s.method.repetitions.baseline} runs per scenario). In a cascade such as{' '}
        <code>redis_down</code> the baseline restarts a healthy service that only fails because of Redis, and still reports success.
      </p>
    </Card>
  )
}

// --- 3. detection -----------------------------------------------------------------------------------------

function Detection({ s }: { s: ExperimentSummary }) {
  const { multi_agent: ma, baseline: base } = s.comparison
  return (
    <Card title="Detection: no difference" right={<Badge tone="mute">same Monitoring Agent in both</Badge>}>
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-4">
        <Tile label="Detection recall">
          <RateLine who="Multi-Agent" color={MULTI} rate={ma.detection_recall} />
          <RateLine who="Baseline" color={BASE} rate={base.detection_recall} />
        </Tile>
        <Tile label="Detection precision">
          <RateLine who="Multi-Agent" color={MULTI} rate={ma.detection_precision} />
          <RateLine who="Baseline" color={BASE} rate={base.detection_precision} />
        </Tile>
        <Tile label="False alarms (healthy traffic)">
          <Line who="Multi-Agent" color={MULTI}>
            {ma.false_alarms} in {ma.control_observed_min} min
          </Line>
          <Line who="Baseline" color={BASE}>
            {base.false_alarms} in {base.control_observed_min} min
          </Line>
        </Tile>
        <Tile label="Time to detect (MTTD)">
          <Line who="Multi-Agent" color={MULTI}>
            median {ma.mttd ? Math.round(ma.mttd.median) : '—'} s
          </Line>
          <Line who="Baseline" color={BASE}>
            median {base.mttd ? Math.round(base.mttd.median) : '—'} s
          </Line>
        </Tile>
      </div>
      <p className="mt-3 text-xs text-slate-400">
        Both systems use the same thresholds, so they find faults equally well and equally fast. The difference is what happens after
        detection.
      </p>
    </Card>
  )
}

// --- 4. safety and verification ------------------------------------------------------------------------

function SafetyVerification({ s }: { s: ExperimentSummary }) {
  const f = s.forced_plans
  const failed = s.per_scenario.multi_agent.find((r) => r.scenario_id === 'failed_recovery')
  const caught = failed ? failed.planned - failed.false_claims.k : null
  const safetyRun = s.per_scenario.multi_agent.find((r) => r.scenario_id === 'safety_rejection')
  return (
    <Card title="Safety and Verification" right={<span className="text-xs text-slate-500">Multi-Agent only · Planning was forced in these scenarios</span>}>
      <div className="grid gap-3 md:grid-cols-2">
        <Tile label="Unsafe plans rejected by Safety" note={`${safetyRun?.title ?? 'Safety rejection'}: nothing was executed.`}>
          <Line who="Rejected" color={MULTI}>
            {f.unsafe_rejected.text}
          </Line>
          <Line who="Safe approved" color={MULTI}>
            {f.safe_approved.text}
          </Line>
        </Tile>
        <Tile
          label="Failed recovery caught by Verification"
          note={`${failed?.title ?? 'Failed recovery'}: the restart ran but did not fix the fault. No success was claimed.`}
        >
          <Line who="Caught" color={MULTI}>
            {failed && caught != null ? `${caught}/${failed.planned} (${Math.round((caught / failed.planned) * 100)}%)` : '—'}
          </Line>
          <Line who="False claims" color={MULTI}>
            {f.false_claims.text}
          </Line>
        </Tile>
      </div>
      <p className="mt-3 flex items-center gap-2 text-xs text-slate-400">
        Safety and verification have no baseline to compare with. Diagnosis was the real one: RCA Top-1 {f.rca_top1.text}.
        <Tip text="The baseline has no Safety or Verification step, so there is nothing to compare these with." align="left" />
      </p>
    </Card>
  )
}

// --- 5. cost ------------------------------------------------------------------------------------------------

function CostBar({ who, color, stats, max }: { who: string; color: string; stats: TimeStats | null; max: number }) {
  if (!stats) return null
  return (
    <div>
      <div className="flex items-baseline justify-between text-sm">
        <span className="text-slate-300">{who}</span>
        <span className="font-mono text-slate-100">
          median {seconds(stats.median)} <span className="text-xs text-slate-500">(range {seconds(stats.min)} to {seconds(stats.max)}, n={stats.n})</span>
        </span>
      </div>
      <div className="mt-1 h-2.5 rounded bg-slate-800">
        <div className="h-full rounded" style={{ width: `${Math.max(1.5, (stats.median / max) * 100)}%`, background: color }} />
      </div>
    </div>
  )
}

function Cost({ s }: { s: ExperimentSummary }) {
  const { multi_agent: ma, baseline: base } = s.cost
  const max = Math.max(ma?.median ?? 0, base?.median ?? 0, 1)
  return (
    <Card title="Cost: analysis time" right={<span className="text-xs text-slate-500">first alarm to the end of the analysis</span>}>
      <div className="space-y-3">
        <CostBar who="Multi-Agent (LLM)" color={MULTI} stats={ma} max={max} />
        <CostBar who="Baseline" color={BASE} stats={base} max={max} />
      </div>
      <p className="mt-3 flex items-center gap-2 text-xs text-slate-400">
        Detection time is the same; the extra time is analysis.
        <Tip text="The model call dominates the Multi-Agent time (retries included). The extra analysis time is spent on diagnosis, planning and verification." align="left" />
      </p>
    </Card>
  )
}

// --- 6. method and limits -----------------------------------------------------------------------------------

function Method({ s }: { s: ExperimentSummary }) {
  const m = s.method
  const models = s.systems.multi_agent.models.join(', ')
  return (
    <Card title="Method and limits">
      <ul className="list-disc space-y-1.5 pl-5 text-sm text-slate-300">
        <li>
          Every run starts from a clean system, injects one fault and compares the result with the known root cause. Whether the system
          really recovered is checked independently of its own claim.
        </li>
        <li>
          Repetitions per fault scenario: Multi-Agent {m.repetitions.multi_agent}, baseline {m.repetitions.baseline}, plus{' '}
          {m.control_runs.baseline} healthy control runs each. With so few runs the 95% intervals are wide.
        </li>
        <li>One demo system (four services) with injected faults, not real production incidents.</li>
        <li>
          The real model ({models || 'LLM'}) ran on the free tier, which allows about 20 requests per model per day. The Multi-Agent runs
          were stopped at {m.repetitions.multi_agent} repetitions; {m.incomplete_attempts.llm_unavailable} attempts failed only because the
          model was unavailable (timeouts and quota) and were repeated, not counted as wrong answers.
        </li>
        <li>
          In the safety and failed-recovery scenarios only Planning is forced; they test Safety and Verification, not the model's planning.
        </li>
        <li>The baseline is deliberately simple (worst-looking service, no verification).</li>
      </ul>
      <p className="mt-3 text-sm">
        <a className="text-sky-400 underline hover:text-sky-300" href={REPORT_URL} target="_blank" rel="noreferrer">
          Full report with every run (GitHub)
        </a>
        <span className="text-slate-500"> · </span>
        <a className="text-sky-400 underline hover:text-sky-300" href="/api/experiments/report" target="_blank" rel="noreferrer">
          same report from this API
        </a>
        <span className="ml-2 text-xs text-slate-500">figures generated {s.generated_at}</span>
      </p>
    </Card>
  )
}

export default function Experiments() {
  const { data, error } = usePoll(api.experimentSummary, 5000, 'experiment-summary')
  if (!data)
    return error ? (
      <ErrorNote>Experiment results unavailable: {error}. Is the backend running on port 8000? Retrying…</ErrorNote>
    ) : (
      <div className="space-y-4">
        <SkeletonCard lines={4} />
        <SkeletonCard lines={6} />
      </div>
    )
  return (
    <div className="space-y-4">
      <p className="flex flex-wrap items-center gap-2 text-sm text-slate-400">
        {data.systems.multi_agent.name} against {data.systems.baseline.name}: {data.per_scenario.baseline.filter((r) => r.kind === 'fault').length} fault scenarios and a healthy control.
        <Tip text="Detection is identical for both; the difference is in what happens after a fault is detected. Measured with the agents before the advanced features (hypothesis testing, memory, traces, risk levels) were added; those have not been re-measured with the real model yet." />
      </p>
      <Headline s={data} />
      <PerScenario s={data} />
      <Detection s={data} />
      <SafetyVerification s={data} />
      <Cost s={data} />
      <Method s={data} />
      <Ablation />
    </div>
  )
}
