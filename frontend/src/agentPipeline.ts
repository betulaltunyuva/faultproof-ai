import type { AgentDecision, Incident, Json, SimReport, StageName } from './api'
import { actionText, type Tone } from './format'

export const STAGE_ORDER: StageName[] = ['monitoring', 'diagnosis', 'planning', 'simulation', 'safety', 'recovery', 'verification']
export const STAGE_LABEL: Record<StageName, string> = {
  monitoring: 'Monitoring',
  diagnosis: 'Diagnosis',
  planning: 'Planning',
  simulation: 'Simulation',
  safety: 'Safety',
  recovery: 'Recovery',
  verification: 'Verification',
}

export type StepState = 'pending' | 'running' | 'ok' | 'failed' | 'skipped'
export interface PipelineStep {
  stage: StageName
  state: StepState
  /** Safety said no: shown as a stop, not as a crash. */
  blocked?: boolean
  /** Seconds the step took (or has taken so far while it runs); null when it cannot be told from the records. */
  durationS: number | null
  summary: string
}

const str = (v: unknown): string => (typeof v === 'string' ? v : v == null ? '' : String(v))
const arr = (v: unknown): Json[] => (Array.isArray(v) ? (v as Json[]) : [])
const ms = (iso: string | null | undefined) => (iso ? new Date(iso).getTime() : NaN)
const clip = (s: string, n = 90) => (s.length > n ? `${s.slice(0, n - 1)}…` : s)
const action = (a: { type: string; target: string | null } | null | undefined, opts?: { done?: boolean; detail?: string | null }) => actionText(a, opts)

/**
 * The analysis round the story is about. Normally the latest one. But once a round has executed a recovery that
 * verification confirmed, later rounds that did not act (the agents re-analyse an incident whose findings were
 * updated) do not replace it: the story stays with the fix that was verified.
 */
export function storyRound(decisions: AgentDecision[]): number {
  const latest = Math.max(1, ...decisions.map((d) => d.round))
  const verified = decisions.filter((d) => d.agent === 'verification' && d.output.verified === true && decisions.some((r) => r.agent === 'recovery' && r.round === d.round)).map((d) => d.round)
  const fixed = verified.length ? Math.max(...verified) : 0
  const acted = (r: number) => decisions.some((d) => d.round === r && d.agent === 'recovery')
  return fixed && ![...new Set(decisions.map((d) => d.round))].some((r) => r > fixed && acted(r)) ? fixed : latest
}

/** The root cause the story's diagnosis named (falls back to the incident's own ranking). */
export function rootCauseOf(incident: Incident | null, decisions: AgentDecision[]): string | null {
  const round = storyRound(decisions)
  const d = decisions.filter((x) => x.agent === 'diagnosis' && x.status === 'ok' && x.round === round).at(-1)
  const top = arr(d?.output.candidates)[0]
  return (top ? str(top.service) : '') || incident?.root_cause_candidates[0]?.service || null
}

/**
 * Where the agents are, derived only from what they recorded: the incident (current round's stage fields)
 * and its agent decisions. Nothing is guessed: a step is "running" only while its predecessor is done and
 * no final result has been written.
 */
export function derivePipeline(
  incident: Incident | null,
  decisions: AgentDecision[],
  opts: { now?: number; detectionS?: number | null; ended?: boolean; simulations?: SimReport[] | null } = {},
): PipelineStep[] {
  const now = opts.now ?? Date.now()
  const steps = Object.fromEntries(STAGE_ORDER.map((s) => [s, { stage: s, state: 'pending', durationS: null, summary: '' } as PipelineStep])) as Record<StageName, PipelineStep>
  if (!incident) {
    steps.monitoring = opts.ended
      ? { ...steps.monitoring, state: 'failed', summary: 'No alarm was opened' }
      : { ...steps.monitoring, state: 'running', summary: 'Watching for the failure…' }
    return finish(steps, false)
  }

  const round = storyRound(decisions)
  const cur = decisions.filter((d) => d.round === round)
  const last = (agent: string, pred: (d: AgentDecision) => boolean = () => true) => cur.filter((d) => d.agent === agent && pred(d)).at(-1)
  const final = decisions.filter((d) => d.agent === 'orchestrator').at(-1)
  const done = !!final || !!opts.ended
  const faults = incident.faults

  const diag = last('diagnosis')
  const plan = last('planning')
  const safety = last('safety', (d) => d.output.gate !== 'retry')
  const approval = last('approval')
  const recovery = last('recovery')
  const verification = last('verification')
  // the counterfactual simulator records its own report (not an agent decision); null = not loaded / not known
  const sims = opts.simulations ?? null
  const sim = sims ? sims.filter((x) => x.round === round).at(-1) : undefined

  // each step starts when the one before it ended
  const t0 = ms(incident.detected_at)
  const end = (d: AgentDecision | undefined) => (d ? ms(d.created_at) : NaN)
  const startOf: Record<StageName, number> = {
    monitoring: t0,
    diagnosis: Math.max(t0, ...decisions.filter((d) => d.round < round).map((d) => ms(d.created_at))),  // a new round starts where the last one stopped
    planning: end(diag),
    simulation: sim ? ms(sim.created_at) : end(plan),
    safety: sim?.finished_at ? ms(sim.finished_at) : end(plan),
    recovery: Math.max(end(safety) || 0, end(approval) || 0) || NaN,
    verification: end(recovery),
  }
  const endOf: Record<StageName, number> = {
    monitoring: t0,
    diagnosis: end(diag),
    planning: end(plan),
    simulation: sim?.finished_at ? ms(sim.finished_at) : NaN,
    safety: Math.max(end(safety) || 0, end(approval) || 0) || NaN,
    recovery: end(recovery),
    verification: end(verification),
  }
  const take = (stage: StageName, state: StepState, summary: string) => {
    const from = startOf[stage]
    const to = state === 'running' ? now : endOf[stage]
    const dur = Number.isFinite(from) && Number.isFinite(to) && to >= from ? (to - from) / 1000 : null
    // Monitoring: the Chaos Lab knows when the fault was injected (MTTD); otherwise the confirmation time, first failing check -> incident
    const confirm = incident.first_bad_at ? (t0 - ms(incident.first_bad_at)) / 1000 : NaN
    const mon = opts.detectionS ?? (Number.isFinite(confirm) && confirm >= 0 ? confirm : null)
    steps[stage] = { ...steps[stage], state, summary, durationS: stage === 'monitoring' ? mon : dur, blocked: steps[stage].blocked }
  }

  take('monitoring', 'ok', `${incident.affected_services.length} service${incident.affected_services.length === 1 ? '' : 's'} affected`)

  let before = true // everything before this step went fine
  const running = (ok: boolean) => ok && !done
  // Diagnosis
  if (!diag) take('diagnosis', running(before) ? 'running' : 'pending', running(before) ? 'Collecting evidence, ranking causes…' : '')
  else if (diag.status !== 'ok') take('diagnosis', 'failed', clip(str(diag.output.error) || 'Diagnosis failed'))
  else {
    const top = arr(diag.output.candidates)[0]
    const evidence = Array.isArray(top?.evidence_ids) ? top.evidence_ids.length : 0
    const causes = faults.length > 1 ? faults.map((f) => f.root_cause) : top ? [str(top.service)] : []
    take('diagnosis', 'ok', causes.length > 1 ? `${causes.length} root causes: ${causes.join(', ')}` : causes.length ? `Root cause: ${causes[0]}, ${evidence} evidence` : 'No root cause named')
    if (diag.output.source === 'fallback') steps.diagnosis.summary += ' (rule-based)'
  }
  before = steps.diagnosis.state === 'ok'
  // Planning
  if (!plan) take('planning', running(before) ? 'running' : 'pending', running(before) ? 'Choosing a recovery action…' : '')
  else if (plan.status !== 'ok') take('planning', 'failed', clip(str(plan.output.error) || 'Planning failed'))
  else {
    const multi = faults.length > 1
    take('planning', 'ok', multi ? `${faults.filter((f) => f.action && f.action.type !== 'no_action').length} actions planned` : `Proposed: ${action(incident.proposed_action) || 'none'}`)
  }
  before = steps.planning.state === 'ok'
  // Simulation (counterfactual: the plan is tried in a throw-away copy of the system first)
  const decided = !!safety || incident.safety_decision !== 'pending'
  if (before && sim?.status === 'running') take('simulation', 'running', 'Trying the plan in a sandbox copy…')
  else if (before && sim && sim.status === 'completed' && sim.decision === 'apply_selected') {
    const chosen = sim.plans.find((pl) => pl.plan_id === sim.selected_plan_id)
    const first = chosen?.steps[0]?.action ?? null
    take('simulation', 'ok', first ? `Sandbox recovered with ${action(first)}` : 'The plan recovered the sandbox')
  } else if (before && sim && sim.status === 'completed' && sim.decision === 'stop_automatic') {
    take('simulation', 'failed', 'No plan recovered the sandbox: nothing runs on the real system')
    steps.simulation.blocked = true
  } else if (before && sim && (sim.decision === 'proceed_unsimulated' || sim.decision === 'not_simulated')) take('simulation', 'skipped', 'Could not be simulated; the normal checks apply')
  else if (before && sim && (sim.status === 'error' || sim.status === 'cancelled')) take('simulation', 'skipped', `Simulation ${sim.status}; the normal checks apply`)
  else if (before && sims && !sim && decided) take('simulation', 'skipped', 'Not used for this system')
  else if (before && sims && !sim && !done) take('simulation', 'pending', '')
  // a skipped simulation does not stop the chain
  before = steps.planning.state === 'ok' && steps.simulation.state !== 'failed'
  // Safety (rules only)
  const sd = incident.safety_decision
  const anyFaultApproved = faults.some((f) => f.safety_decision === 'approved')
  const waiting = sd === 'awaiting_approval' || faults.some((f) => f.status === 'awaiting_approval')
  if (before && waiting) take('safety', 'running', 'Waiting for a human to approve')
  else if (before && (sd === 'approved' || anyFaultApproved)) take('safety', 'ok', faults.length > 1 ? 'Approved per fault' : 'Approved by the rules')
  else if (before && sd === 'rejected' && !anyFaultApproved) {
    const reasons = Array.isArray(safety?.output.reasons) ? safety.output.reasons.map(String) : []
    take('safety', 'failed', `Blocked: ${clip(reasons[0] ?? 'rejected', 70)}`)
    steps.safety.blocked = true
  } else if (before) take('safety', running(true) ? 'running' : 'pending', running(true) ? 'Checking the safety rules…' : '')
  before = steps.safety.state === 'ok'
  // Recovery
  const rs = incident.recovery_status
  const recFault = faults.find((f) => f.recovery_status === 'executed')
  if (before && (faults.some((f) => f.status === 'recovering') || rs === 'in_progress')) take('recovery', 'running', 'Applying the action…')
  else if (before && (rs === 'executed' || recFault)) take('recovery', 'ok', faults.length > 1 ? `${faults.filter((f) => f.recovery_status === 'executed').length} actions executed` : `${action(incident.proposed_action, { done: true, detail: str(recovery?.output.detail) })}`)
  else if (before && (rs === 'failed' || faults.some((f) => f.recovery_status === 'failed'))) take('recovery', 'failed', clip(str(recovery?.output.error) || 'The action failed'))
  else if (before) take('recovery', running(true) ? 'running' : 'pending', running(true) ? 'Waiting for the executor…' : '')
  before = steps.recovery.state === 'ok'
  // Verification (a real transaction, not the command's exit code)
  const vs = incident.verification_status
  const verifiedFaults = faults.filter((f) => f.status === 'recovered').length
  if (faults.length && incident.recovery_state === 'FULLY_RECOVERED') take('verification', 'ok', `Verified: ${verifiedFaults}/${faults.length} faults fixed`)
  else if (faults.length && (incident.recovery_state === 'PARTIALLY_RECOVERED' || incident.recovery_state === 'FAILED')) take('verification', 'failed', `Only ${verifiedFaults}/${faults.length} faults verified fixed`)
  else if (before && vs === 'passed') take('verification', 'ok', verificationLine(verification))
  else if (before && vs === 'failed') take('verification', 'failed', clip(str(verification?.output.summary) || 'The system is still failing'))
  else if (before) take('verification', running(true) ? 'running' : 'pending', running(true) ? 'Running the real transaction…' : '')

  return finish(steps, done)
}

function verificationLine(d: AgentDecision | undefined): string {
  if (!d) return 'Verified'
  const need = Number(d.input_summary.required_passes) || 0
  const checks = arr(d.output.checks)
  let streak = 0
  for (const c of [...checks].reverse()) if (c.healthy) streak++
  else break
  return need ? `Verified: ${Math.min(streak, need)}/${need} checks passed` : 'Verified: the real transaction passes'
}

/** Steps after a failure or a refusal were never reached; once the run is over, unreached steps are "skipped". */
function finish(steps: Record<StageName, PipelineStep>, done: boolean): PipelineStep[] {
  const list = STAGE_ORDER.map((s) => steps[s])
  const stop = list.findIndex((s) => s.state === 'failed')
  list.forEach((s, i) => {
    if ((stop >= 0 && i > stop && (s.state === 'pending' || s.state === 'running')) || (done && (s.state === 'pending' || s.state === 'running'))) {
      s.state = 'skipped'
      s.summary = ''
      s.durationS = null
    }
  })
  return list
}

/** Time of all steps that ran, and the one that took longest (where to look first to shorten the recovery). */
export function pipelineTiming(steps: PipelineStep[]): { totalS: number; longest: PipelineStep | null } | null {
  const timed = steps.filter((s) => s.durationS != null && s.state !== 'skipped' && s.state !== 'pending')
  if (timed.length < 2) return null
  const longest = timed.reduce((a, b) => ((b.durationS ?? 0) > (a.durationS ?? 0) ? b : a))
  return { totalS: timed.reduce((sum, s) => sum + (s.durationS ?? 0), 0), longest }
}

export const STEP_TONE = (s: PipelineStep): Tone =>
  s.state === 'ok' ? 'ok' : s.state === 'failed' ? (s.blocked ? 'warn' : 'bad') : s.state === 'running' ? 'info' : 'mute'

export const STEP_WORD: Record<StepState, string> = {
  pending: 'Waiting',
  running: 'Running',
  ok: 'Passed',
  failed: 'Failed',
  skipped: 'Skipped',
}
