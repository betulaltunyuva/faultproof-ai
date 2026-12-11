import { useState } from 'react'
import { api, type Incident, type SimMetrics, type SimPlan, type SimPlanStatus, type SimReport } from './api'
import { actionText, type Tone } from './format'
import { Badge } from './ui'
import { usePoll } from './usePoll'

const PLAN_STATUS: Record<SimPlanStatus, { label: string; tone: Tone }> = {
  PENDING: { label: 'waiting', tone: 'mute' },
  RUNNING: { label: 'simulating…', tone: 'info' },
  RECOVERED: { label: 'recovered in the sandbox', tone: 'ok' },
  PARTIALLY_RECOVERED: { label: 'partially recovered', tone: 'warn' },
  FAILED: { label: 'failed in the sandbox', tone: 'bad' },
  INCONCLUSIVE: { label: 'inconclusive', tone: 'mute' },
  UNSUPPORTED: { label: 'unsupported', tone: 'mute' },
  REJECTED: { label: 'rejected by Safety (not run)', tone: 'warn' },
  ERROR: { label: 'simulation error', tone: 'bad' },
  TIMEOUT: { label: 'timed out', tone: 'warn' },
  CANCELLED: { label: 'cancelled', tone: 'mute' },
}

const DECISION: Record<string, { label: string; tone: Tone }> = {
  apply_selected: { label: 'a simulated plan was selected', tone: 'ok' },
  stop_automatic: { label: 'automatic action stopped', tone: 'warn' },
  proceed_unsimulated: { label: 'NOT simulated: normal safety pipeline continues', tone: 'info' },
  not_simulated: { label: 'not simulated', tone: 'mute' },
}

const pct = (v: number | null) => (v == null ? 'not measured' : `${(v * 100).toFixed(0)} %`)
const sec = (v: number | null) => (v == null ? 'not measured' : `${v.toFixed(2)} s`)

function Measure({ label, base, before, after, fmt }: { label: string; base?: number | null; before: number | null | undefined; after: number | null | undefined; fmt: (v: number | null) => string }) {
  return (
    <div>
      <div className="text-[11px] uppercase tracking-wide text-slate-500">{label}</div>
      <div className="text-slate-200">
        {base !== undefined && (
          <>
            {fmt(base)} <span className="text-slate-500">→</span>{' '}
          </>
        )}
        {fmt(before ?? null)} <span className="text-slate-500">→</span> {fmt(after ?? null)}
      </div>
    </div>
  )
}

function PlanCard({ plan, rank, selected, applied, why }: { plan: SimPlan; rank: number | undefined; selected: boolean; applied: boolean; why: string | undefined }) {
  const s = PLAN_STATUS[plan.status]
  const m = (x: SimMetrics | null) => x
  return (
    <li className={`space-y-2 rounded-md border p-3 text-xs ${selected ? 'border-emerald-500/50 bg-emerald-500/5' : 'border-slate-800 bg-slate-950/50'}`}>
      <div className="flex flex-wrap items-center gap-2 text-sm">
        {rank != null && <span className="font-mono text-slate-500">#{rank}</span>}
        <span className="font-mono text-slate-500">{plan.plan_id}</span>
        <span className="font-semibold text-slate-100">{plan.label}</span>
        <Badge tone={s.tone}>{s.label}</Badge>
        {selected && <Badge tone="ok">selected</Badge>}
        {applied && <Badge tone="info">applied to the real system</Badge>}
        {plan.risk_level && <Badge tone={plan.risk_level === 'low' ? 'ok' : plan.risk_level === 'medium' ? 'warn' : 'bad'}>{plan.risk_level} risk</Badge>}
      </div>
      <div className="text-slate-500">{plan.source}</div>
      {plan.safety && (
        <div className={plan.safety.approved ? 'text-slate-400' : 'text-amber-300'}>
          Safety Agent (simulation + real-system permission): {plan.safety.approved ? 'allowed' : 'refused'}
          {plan.safety.reasons.length > 0 && <> · {plan.safety.reasons.join('; ')}</>}
        </div>
      )}
      {plan.baseline && (
        <div className="text-slate-500">
          A degradation, not a failure: measured as sandbox normal → with the fault → after the plan; the plan must bring it back to normal.
        </div>
      )}
      {(plan.before || plan.after) && (
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-4">
          <Measure label="error rate" base={plan.baseline ? plan.baseline.error_rate : undefined} before={m(plan.before)?.error_rate} after={m(plan.after)?.error_rate} fmt={pct} />
          <Measure label="p95 latency" base={plan.baseline ? plan.baseline.p95_s : undefined} before={m(plan.before)?.p95_s} after={m(plan.after)?.p95_s} fmt={sec} />
          <div>
            <div className="text-[11px] uppercase tracking-wide text-slate-500">recovery time</div>
            <div className="text-slate-200">{plan.recovery_time_s == null ? 'not measured' : `${plan.recovery_time_s.toFixed(1)} s`}</div>
          </div>
          <div>
            <div className="text-[11px] uppercase tracking-wide text-slate-500">interrupts</div>
            <div className="text-slate-200">{plan.affected_services.length} service(s)</div>
          </div>
        </div>
      )}
      {plan.fault_checks.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {plan.fault_checks.map((c) => (
            <Badge key={c.fault_id} tone={c.repaired ? 'ok' : c.reproduced ? 'bad' : 'mute'} title={c.detail}>
              {c.fault_id} {c.root_cause}: {c.repaired == null ? 'not reproduced' : c.repaired ? 'repaired' : 'still failing'}
            </Badge>
          ))}
        </div>
      )}
      {plan.step_results.length > 0 && (
        <ul className="space-y-0.5 text-slate-400">
          {plan.step_results.map((r) => (
            <li key={r.step_id}>
              <span className="font-mono text-slate-500">{r.step_id}</span> {actionText(r.action)}: {r.status} · {r.detail}
            </li>
          ))}
        </ul>
      )}
      {plan.side_effects.length > 0 && (
        <ul className="space-y-0.5 text-amber-300/90">
          {plan.side_effects.map((e) => (
            <li key={e}>side effect: {e}</li>
          ))}
        </ul>
      )}
      {plan.verification && (
        <div className={plan.verification.verified ? 'text-emerald-300/90' : 'text-red-300/90'}>Verification Agent (sandbox): {plan.verification.summary}</div>
      )}
      {plan.summary && <div className="text-slate-400">{plan.summary}</div>}
      {why && <div className="text-slate-500">ranking: {why}</div>}
      {plan.not_measured.length > 0 && <div className="text-slate-500">not measured: {plan.not_measured.join(', ')}</div>}
      <div className="text-slate-600">
        {plan.sandbox_project ? <>sandbox {plan.sandbox_project} · {plan.cleaned_up ? 'removed' : plan.cleaned_up === false ? 'NOT fully removed' : 'running'}</> : 'no sandbox was started'}
        {plan.duration_s != null && <> · {plan.duration_s.toFixed(0)} s</>}
      </div>
    </li>
  )
}

function Report({ report, incident }: { report: SimReport; incident: Incident }) {
  const [message, setMessage] = useState<string | null>(null)
  const decision = report.decision ? DECISION[report.decision] : null
  const rankOf = new Map(report.ranking.map((r) => [r.plan_id, r]))
  const real = report.real
  const cancel = async () => {
    try {
      await api.cancelSimulation(report.incident_id)
      setMessage('cancel requested')
    } catch (e) {
      setMessage((e as Error).message)
    }
  }
  return (
    <div className="space-y-3 rounded-md border border-slate-800 bg-slate-950/40 p-3">
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <span className="font-mono text-xs text-slate-500">{report.simulation_id}</span>
        <span className="text-xs text-slate-500">round {report.round}</span>
        {report.status === 'running' ? <Badge tone="info">running</Badge> : decision ? <Badge tone={decision.tone}>{decision.label}</Badge> : <Badge tone="mute">{report.status}</Badge>}
        {report.status === 'running' && (
          <button onClick={cancel} className="rounded border border-slate-600 px-2 py-0.5 text-xs text-slate-300 hover:border-red-400 hover:text-red-300">
            cancel
          </button>
        )}
        {message && <span className="text-xs text-slate-400">{message}</span>}
      </div>
      <div className="text-xs text-slate-400">
        detected: {incident.faults.length > 0 ? incident.faults.map((f) => `${f.fault_id} ${f.root_cause}`).join(', ') : incident.root_cause_candidates[0]?.service ?? '—'} · affected: {incident.affected_services.join(', ')}
      </div>
      {report.reproduction && (
        <div className="text-xs text-slate-400">
          reproduced in the sandbox (read from the real system, GET only):{' '}
          {report.reproduction.entries.filter((e) => e.reproduce).map((e) => `${e.service} ${e.reproduce === 'stop' ? 'stopped' : `fault ${JSON.stringify(e.fault_config)}`}`).join(', ') || <span className="text-amber-300">nothing could be re-created</span>}
        </div>
      )}
      <ul className="space-y-2">
        {report.plans.map((p) => (
          <PlanCard
            key={p.plan_id}
            plan={p}
            rank={rankOf.get(p.plan_id)?.rank}
            selected={p.plan_id === report.selected_plan_id}
            applied={real.applied_plan_id === p.plan_id}
            why={rankOf.get(p.plan_id)?.reason}
          />
        ))}
      </ul>
      {report.rationale && (
        <div className="rounded-md bg-slate-900 px-3 py-2 text-xs text-slate-300">
          <span className="font-semibold text-slate-200">Why: </span>
          {report.rationale}
        </div>
      )}
      {report.decision && report.decision !== 'not_simulated' && (
        <div className="space-y-1 text-xs text-slate-400">
          <div className="font-semibold uppercase tracking-wide text-slate-500">Real system</div>
          <div>
            Safety Agent (checked again before the real action; a simulation never replaces it): <b className="text-slate-200">{real.safety_decision ?? 'not reached'}</b>
            {real.risk && <> · risk {real.risk}</>}
          </div>
          <div>
            recovery: <b className="text-slate-200">{real.recovery ?? 'not executed'}</b> · verification:{' '}
            <b className="text-slate-200">{real.verification == null ? 'not run' : real.verification ? 'passed' : 'failed'}</b>
            {real.recovery_state && <> · overall: {real.recovery_state.replace('_', ' ').toLowerCase()}</>}
          </div>
        </div>
      )}
    </div>
  )
}

/** Counterfactual Recovery Simulator: what was tried in the isolated sandboxes before the real system was touched. */
export default function Simulation({ incident }: { incident: Incident }) {
  const { data } = usePoll(() => api.incidentSimulations(incident.incident_id), 3000, `sim-${incident.incident_id}`)
  if (!data || data.length === 0) return null
  return (
    <section className="space-y-3 rounded-lg border border-slate-700 bg-slate-900/60 p-3">
      <div className="flex flex-wrap items-center gap-2">
        <h3 className="text-sm font-semibold uppercase tracking-wide text-slate-300">Counterfactual recovery simulation</h3>
        <span className="text-xs text-slate-500">recovery plans tried in isolated copies of the system before the real one is touched</span>
      </div>
      {data.map((r) => (
        <Report key={r.simulation_id} report={r} incident={incident} />
      ))}
    </section>
  )
}
