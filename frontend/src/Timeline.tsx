import { Fragment, type ReactNode } from 'react'
import type { AgentDecision, Incident, Json } from './api'
import { fmtTime, type Tone } from './format'
import { RESULT_LABEL } from './outcome'
import { Badge } from './ui'

// --- tolerant accessors: decision payloads are free-form JSON written by the agents -------------
const arr = (v: unknown): Json[] => (Array.isArray(v) ? (v as Json[]) : [])
const strs = (v: unknown): string[] => (Array.isArray(v) ? v.map(String) : [])
const str = (v: unknown): string => (typeof v === 'string' ? v : v == null ? '' : String(v))

const TONE_BORDER: Record<Tone, string> = {
  ok: 'border-emerald-500/40',
  bad: 'border-red-500/60 bg-red-950/20',
  warn: 'border-amber-500/50 bg-amber-950/10',
  info: 'border-slate-700',
  mute: 'border-slate-700',
}
const TONE_DOT: Record<Tone, string> = {
  ok: 'bg-emerald-400',
  bad: 'bg-red-500',
  warn: 'bg-amber-400',
  info: 'bg-sky-400',
  mute: 'bg-slate-500',
}

function Step({
  agent,
  tone,
  title,
  time,
  badge,
  children,
}: {
  agent: string
  tone: Tone
  title: string
  time?: string
  badge?: ReactNode
  children?: ReactNode
}) {
  return (
    <li className="relative pl-8">
      <span className={`absolute left-0 top-3 h-3 w-3 rounded-full ring-4 ring-slate-900 ${TONE_DOT[tone]}`} />
      <div className={`rounded-lg border p-3 ${TONE_BORDER[tone]}`}>
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-xs font-semibold uppercase tracking-wide text-slate-400">{agent}</span>
          <span className="text-sm font-medium text-slate-100">{title}</span>
          {badge}
          {time && <span className="ml-auto text-xs text-slate-500">{time}</span>}
        </div>
        {children && <div className="mt-2 space-y-2 text-sm text-slate-300">{children}</div>}
      </div>
    </li>
  )
}

function Chip({ children, title }: { children: ReactNode; title?: string }) {
  return (
    <span title={title} className="rounded bg-slate-800 px-1.5 py-0.5 font-mono text-xs text-slate-300">
      {children}
    </span>
  )
}

function Failure({ d }: { d: AgentDecision }) {
  return (
    <p className="rounded bg-red-500/10 px-2 py-1 text-red-300">
      {d.status === 'invalid_output' ? 'Invalid output rejected: ' : 'Error: '}
      {str(d.output.error) || 'no detail recorded'}
    </p>
  )
}

function attemptLabel(d: AgentDecision): string {
  return d.attempt > 1 ? ` (attempt ${d.attempt})` : ''
}

// --- one renderer per agent ------------------------------------------------------------------

function MonitoringStep({ incident }: { incident: Incident }) {
  return (
    <Step agent="Monitoring" tone="info" title="Incident detected" time={fmtTime(incident.detected_at)}>
      <div className="flex flex-wrap items-center gap-1.5">
        <span className="text-slate-400">Affected:</span>
        {incident.affected_services.map((s) => (
          <Chip key={s}>{s}</Chip>
        ))}
      </div>
      <ul className="list-disc space-y-0.5 pl-5">
        {incident.symptoms.map((s, i) => (
          <li key={i}>{s}</li>
        ))}
      </ul>
    </Step>
  )
}

function DiagnosisStep({ d }: { d: AgentDecision }) {
  if (d.status !== 'ok')
    return (
      <Step agent="Diagnosis" tone="bad" title={`Diagnosis failed${attemptLabel(d)}`} time={fmtTime(d.created_at)}>
        <Failure d={d} />
      </Step>
    )
  const evidence = new Map(arr(d.input_summary.evidence).map((e) => [str(e.id), e]))
  const candidates = arr(d.output.candidates)
  const unc = strs(d.output.uncertainties)
  return (
    <Step
      agent="Diagnosis"
      tone={d.output.source === 'fallback' ? 'warn' : 'ok'}
      title={`Root-cause candidates${attemptLabel(d)}`}
      time={fmtTime(d.created_at)}
      badge={
        d.output.source === 'fallback' ? (
          <Badge tone="warn" title={str(d.output.fallback_reason)}>
            rule-based fallback (model unavailable)
          </Badge>
        ) : d.output.source === 'mock' ? (
          <Badge tone="info">mock LLM</Badge>
        ) : undefined
      }
    >
      <ol className="space-y-2">
        {candidates.map((c, i) => {
          const conf = typeof c.confidence === 'number' ? c.confidence : null
          return (
            <li key={i} className="rounded-md bg-slate-800/60 p-2">
              <div className="flex flex-wrap items-center gap-2">
                <Badge tone={i === 0 ? 'bad' : 'mute'}>#{i + 1}</Badge>
                <span className="font-semibold text-slate-100">{str(c.service)}</span>
                {conf != null && (
                  <span className="ml-auto flex items-center gap-2 text-xs text-slate-400">
                    confidence {Math.round(conf * 100)}%
                    <span className="h-1.5 w-16 overflow-hidden rounded bg-slate-700">
                      <span className="block h-full bg-sky-400" style={{ width: `${conf * 100}%` }} />
                    </span>
                  </span>
                )}
              </div>
              <p className="mt-1">{str(c.reason)}</p>
              <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                <span className="text-xs text-slate-500">evidence:</span>
                {strs(c.evidence_ids).map((id) => (
                  <Chip key={id} title={str(evidence.get(id)?.summary) || undefined}>
                    {id}
                  </Chip>
                ))}
              </div>
            </li>
          )
        })}
      </ol>
      <HypothesisPanel report={d.output.hypothesis_testing as Json | undefined} />
      {unc.length > 0 && (
        <div className="rounded-md border border-amber-500/30 bg-amber-500/5 p-2">
          <div className="text-xs font-semibold uppercase text-amber-300">Uncertainties</div>
          <ul className="list-disc pl-5">
            {unc.map((u, i) => (
              <li key={i}>{u}</li>
            ))}
          </ul>
        </div>
      )}
    </Step>
  )
}

/** Rival hypotheses, the read-only tests that were run and the final verdict (scores are heuristic, not probabilities). */
function HypothesisPanel({ report }: { report: Json | undefined }) {
  if (!report) return null
  const hypotheses = arr(report.hypotheses)
  const tests = arr(report.tests)
  const inconclusive = report.inconclusive === true
  return (
    <div className="space-y-2 rounded-md border border-slate-700 bg-slate-900/60 p-2">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-xs font-semibold uppercase text-slate-300">Hypothesis testing</span>
        {inconclusive ? <Badge tone="warn">inconclusive</Badge> : <Badge tone="ok">conclusive</Badge>}
        {report.ranking_changed === true && <Badge tone="info">first guess changed</Badge>}
        <span className="text-xs text-slate-500">{str(report.rounds)} round(s)</span>
      </div>
      <p className="text-xs text-slate-300">{str(report.verdict)}</p>
      <ul className="space-y-1.5">
        {hypotheses.map((h) => (
          <li key={str(h.service)} className="rounded bg-slate-800/60 p-2 text-xs">
            <div className="flex flex-wrap items-center gap-2">
              <Badge tone={h.rank_after === 1 ? 'bad' : 'mute'}>#{str(h.rank_after)}</Badge>
              <span className="font-semibold text-slate-100">{str(h.service)}</span>
              <span className="text-slate-400">
                score {Number(h.score).toFixed(2)}
                {h.llm_confidence != null && ` · model said ${Math.round(Number(h.llm_confidence) * 100)}%`}
                {h.rank_before != null ? ` · was #${str(h.rank_before)}` : ' · not named by the model'}
              </span>
            </div>
            {strs(h.supporting).length > 0 && (
              <div className="mt-1 flex flex-wrap items-center gap-1">
                <span className="text-emerald-300">for:</span>
                {strs(h.supporting).map((id) => (
                  <Chip key={id}>{id}</Chip>
                ))}
              </div>
            )}
            {strs(h.contradicting).map((c) => (
              <div key={c} className="mt-1 text-red-300">
                against: {c}
              </div>
            ))}
            {strs(h.missing_evidence).map((m) => (
              <div key={m} className="mt-1 text-amber-300">
                missing: {m}
              </div>
            ))}
          </li>
        ))}
      </ul>
      {tests.length > 0 && (
        <div className="text-xs">
          <div className="font-semibold text-slate-400">Read-only tests run</div>
          <ul className="list-disc pl-5 text-slate-300">
            {tests.map((t, i) => (
              <li key={i}>
                {str(t.test)} on {str(t.service)}: {t.ok ? str(t.finding) : `could not run (${str(t.finding)})`}
              </li>
            ))}
          </ul>
        </div>
      )}
      <p className="text-[11px] text-slate-500">{str(report.score_note)}</p>
    </div>
  )
}

function MultiPlanSteps({ d }: { d: AgentDecision }) {
  const steps = arr(d.output.steps)
  const unplanned = Object.entries((d.output.unplanned ?? {}) as Record<string, string>)
  return (
    <Step agent="Planning" tone="ok" title={`Recovery plan: ${steps.length} step(s) for ${arr(d.input_summary.faults).length} fault(s)`} time={fmtTime(d.created_at)}>
      <ol className="space-y-2">
        {steps.map((s) => {
          const action = (s.action ?? {}) as Json
          return (
            <li key={str(s.step_id)} className="rounded-md bg-slate-800/60 p-2">
              <div className="flex flex-wrap items-center gap-2">
                <Badge tone="info">{str(s.step_id)}</Badge>
                <Chip>{str(action.type)}</Chip>
                <span className="font-semibold text-slate-100">{str(action.target)}</span>
                <span className="text-xs text-slate-400">for {strs(s.fault_ids).join(', ')}</span>
                {strs(s.depends_on).length > 0 && <span className="text-xs text-slate-500">after {strs(s.depends_on).join(', ')}</span>}
              </div>
              <p className="mt-1">{str(s.rationale)}</p>
              {s.expected_impact != null && <p className="mt-1 text-xs text-slate-400">Expected impact: {str(s.expected_impact)}</p>}
            </li>
          )
        })}
      </ol>
      {unplanned.map(([fid, why]) => (
        <p key={fid} className="rounded bg-amber-500/10 px-2 py-1 text-xs text-amber-200">
          {fid}: {why}
        </p>
      ))}
    </Step>
  )
}

function PlanningStep({ d }: { d: AgentDecision }) {
  if (d.status === 'ok' && d.output.multi_fault === true) return <MultiPlanSteps d={d} />
  if (d.status !== 'ok')
    return (
      <Step agent="Planning" tone="bad" title={`Planning failed${attemptLabel(d)}`} time={fmtTime(d.created_at)}>
        <Failure d={d} />
      </Step>
    )
  const options = arr(d.output.options)
  return (
    <Step agent="Planning" tone="ok" title={`Recovery options${attemptLabel(d)}`} time={fmtTime(d.created_at)}>
      <ol className="space-y-2">
        {options.map((o, i) => {
          // true / false for actions on a service; null for no_action (nothing to allow or forbid)
          const allowed = o.allowed_by_system as boolean | null | undefined
          return (
            <li key={i} className="rounded-md bg-slate-800/60 p-2">
              <div className="flex flex-wrap items-center gap-2">
                <Chip>{str(o.type)}</Chip>
                {o.target != null && <span className="font-semibold text-slate-100">{str(o.target)}</span>}
                {i === 0 && <Badge tone="info">proposed</Badge>}
                {allowed != null && (
                  <Badge tone={allowed ? 'ok' : 'bad'}>{allowed ? 'allowed by system' : 'not allowed by system'}</Badge>
                )}
              </div>
              <p className="mt-1">{str(o.rationale)}</p>
              {o.history_warning != null && <p className="mt-1 text-xs text-amber-300">History: {str(o.history_warning)}</p>}
              {o.history_note != null && <p className="mt-1 text-xs text-slate-400">History: {str(o.history_note)}</p>}
            </li>
          )
        })}
      </ol>
    </Step>
  )
}

function ApprovalStep({ d }: { d: AgentDecision }) {
  const decision = str(d.output.decision)
  const tone: Tone = decision === 'approved' ? 'ok' : decision === 'expired' || decision === 'cancelled' ? 'mute' : 'warn'
  return (
    <Step agent="Approval" tone={tone} title={`Human approval: ${decision || 'error'}`} time={fmtTime(d.created_at)}>
      <p className="text-xs text-slate-400">
        {str(d.input_summary.risk_level)} risk
        {d.output.decided_by ? ` · decided by ${str(d.output.decided_by)}` : ''}
        {d.output.note ? ` · "${str(d.output.note)}"` : ''}
        {d.output.reason ? ` · ${str(d.output.reason)}` : ''}
      </p>
    </Step>
  )
}

function RiskLine({ risk }: { risk: Json | undefined }) {
  if (!risk) return null
  return (
    <p className="text-xs text-slate-400">
      Risk: <span className="font-semibold text-slate-200">{str(risk.level)}</span> ({str(risk.points)} points, {str(risk.decision).replace('_', ' ')}) ·{' '}
      {arr(risk.factors)
        .map((f) => `${str(f.name).replace(/_/g, ' ')} +${str(f.points)}`)
        .join(', ')}
    </p>
  )
}

function SafetyStep({ d }: { d: AgentDecision }) {
  const isGate = d.input_summary.gate != null
  const approved = str(d.output.decision) === 'approved'
  const checks = arr(d.output.checks)
  const reasons = strs(d.output.reasons)
  const title = isGate
    ? approved
      ? 'Retry allowed'
      : 'Retry refused'
    : approved
      ? 'Action approved'
      : 'Action rejected'
  return (
    <Step
      agent="Safety"
      tone={approved ? 'ok' : 'bad'}
      title={title}
      badge={<Badge tone={approved ? 'ok' : 'bad'}>{isGate ? 'retry gate' : approved ? 'approved' : 'rejected'}</Badge>}
      time={fmtTime(d.created_at)}
    >
      {!approved && reasons.length > 0 && (
        <div className="rounded bg-red-500/10 px-2 py-1 text-red-300">
          <div className="text-xs font-semibold uppercase">Reason for rejection</div>
          <ul className="list-disc pl-5">
            {reasons.map((r, i) => (
              <li key={i}>{r}</li>
            ))}
          </ul>
        </div>
      )}
      <RiskLine risk={d.output.risk as Json | undefined} />
      <ul className="divide-y divide-slate-800 rounded-md bg-slate-800/40">
        {checks.map((c, i) => (
          <li key={i} className="flex items-start gap-2 px-2 py-1.5">
            <span className={`mt-0.5 font-bold ${c.passed ? 'text-emerald-400' : 'text-red-400'}`}>{c.passed ? '✓' : '✗'}</span>
            <span className="font-mono text-xs text-slate-200">{str(c.rule)}</span>
            <span className="text-xs text-slate-400">{str(c.detail)}</span>
          </li>
        ))}
      </ul>
    </Step>
  )
}

const RECOVERY_TONE: Record<string, Tone> = { executed: 'ok', noop: 'warn', rejected: 'bad', failed: 'bad' }

function RecoveryStep({ d }: { d: AgentDecision }) {
  const action = (d.input_summary.action ?? {}) as Json
  if (d.status !== 'ok')
    return (
      <Step agent="Recovery" tone="bad" title="Recovery could not run" time={fmtTime(d.created_at)}>
        <Failure d={d} />
      </Step>
    )
  const status = str(d.output.status)
  const tone = RECOVERY_TONE[status] ?? 'mute'
  return (
    <Step
      agent="Recovery"
      tone={tone}
      title={`${str(d.output.action || action.type)} ${str(d.output.target || action.target)}`}
      badge={<Badge tone={tone}>{status}</Badge>}
      time={fmtTime(d.created_at)}
    >
      <p>{str(d.output.detail) || 'No detail returned by the executor.'}</p>
      <p className="text-xs text-slate-500">executor request #{str(d.output.request_id)}</p>
    </Step>
  )
}

function VerificationStep({ d }: { d: AgentDecision }) {
  const verified = d.output.verified === true
  const checks = arr(d.output.checks)
  const problems = [...new Set(checks.flatMap((c) => strs(c.problems)))]
  return (
    <Step
      agent="Verification"
      tone={verified ? 'ok' : 'bad'}
      title={verified ? 'Recovery verified' : 'Verification FAILED'}
      badge={<Badge tone={verified ? 'ok' : 'bad'}>{verified ? 'passed' : 'failed'}</Badge>}
      time={fmtTime(d.created_at)}
    >
      <p>{str(d.output.summary) || str(d.output.error)}</p>
      {checks.length > 0 && (
        <div className="flex flex-wrap items-center gap-1">
          <span className="mr-1 text-xs text-slate-500">{checks.length} checks:</span>
          {checks.map((c, i) => (
            <span
              key={i}
              title={`${fmtTime(str(c.checked_at))} — ${c.healthy ? 'healthy' : strs(c.problems).join('; ')}`}
              className={`h-3 w-3 rounded-sm ${c.healthy ? 'bg-emerald-500' : 'bg-red-500'}`}
            />
          ))}
        </div>
      )}
      {!verified && problems.length > 0 && (
        <ul className="list-disc pl-5 text-red-300">
          {problems.map((p, i) => (
            <li key={i}>{p}</li>
          ))}
        </ul>
      )}
    </Step>
  )
}

function OrchestratorStep({ d }: { d: AgentDecision }) {
  const report = d.output.recovery_report as Json | undefined
  const r = RESULT_LABEL[str(d.output.result)] ?? { label: str(d.output.result), tone: 'mute' as Tone }
  return (
    <Step agent="Orchestrator" tone={r.tone} title={r.label} time={fmtTime(d.created_at)}>
      <p className="text-xs text-slate-400">
        {str(d.output.rounds)} round(s) · {str(d.output.diagnosis_attempts)} diagnosis / {str(d.output.planning_attempts)} planning /{' '}
        {str(d.output.recovery_attempts)} recovery attempt(s)
        {d.output.failed_stage ? ` · failed at ${str(d.output.failed_stage)}` : ''}
      </p>
      {report && (
        <p className="text-xs text-slate-300">
          Risk before: {str((report.risk_before as Json | null)?.level) || 'n/a'} · Risk after: {str(report.risk_after)}
        </p>
      )}
    </Step>
  )
}

function renderDecision(d: AgentDecision) {
  switch (d.agent) {
    case 'diagnosis':
      return <DiagnosisStep key={d.id} d={d} />
    case 'planning':
      return <PlanningStep key={d.id} d={d} />
    case 'safety':
      return <SafetyStep key={d.id} d={d} />
    case 'approval':
      return <ApprovalStep key={d.id} d={d} />
    case 'recovery':
      return <RecoveryStep key={d.id} d={d} />
    case 'verification':
      return <VerificationStep key={d.id} d={d} />
    case 'orchestrator':
      return <OrchestratorStep key={d.id} d={d} />
    default:
      return (
        <Step key={d.id} agent={d.agent} tone={d.status === 'ok' ? 'mute' : 'bad'} title={`Run #${d.attempt}`} time={fmtTime(d.created_at)}>
          {d.status !== 'ok' && <Failure d={d} />}
        </Step>
      )
  }
}

export default function Timeline({ incident, decisions }: { incident: Incident; decisions: AgentDecision[] }) {
  const rounds = [...new Set(decisions.map((d) => d.round))].sort((a, b) => a - b)
  const multi = rounds.length > 1
  return (
    <ol className="relative space-y-3 before:absolute before:bottom-2 before:left-[5px] before:top-2 before:w-px before:bg-slate-700">
      <MonitoringStep incident={incident} />
      {rounds.map((r) => (
        <Fragment key={`round-${r}`}>
          {multi && (
            <li className="pl-8 pt-1 text-xs font-semibold uppercase tracking-wide text-slate-500">
              Round {r}
              {r > 1 && ' — new attempt after a failed verification'}
            </li>
          )}
          {decisions.filter((d) => d.round === r).map(renderDecision)}
        </Fragment>
      ))}
      {decisions.length === 0 && (
        <li className="pl-8 text-sm text-slate-500">Waiting for the agents to analyse this incident…</li>
      )}
    </ol>
  )
}
