import { Eye, FileCheck2, HelpCircle, Wrench, type LucideIcon } from 'lucide-react'
import type { ReactNode } from 'react'
import type { AgentDecision, Incident, Json, SimReport } from './api'
import AdaptiveRecovery from './AdaptiveRecovery'
import AsyncRecovery from './AsyncRecovery'
import CrossSystem from './CrossSystem'
import Faults from './Faults'
import { ago, fmtDateTime, fmtTime } from './format'
import { SimilarIncidentsCard } from './Memory'
import { RunCard } from './Orchestration'
import { Pipeline } from './Pipeline'
import { derivePipeline, rootCauseOf, storyRound } from './agentPipeline'
import RcaPanel from './RcaPanel'
import Simulation from './Simulation'
import SloRecovery from './SloRecovery'
import Strategy from './Strategy'
import Timeline from './Timeline'
import Traces from './Traces'
import { Badge, Details } from './ui'

const arr = (v: unknown): Json[] => (Array.isArray(v) ? (v as Json[]) : [])
const strs = (v: unknown): string[] => (Array.isArray(v) ? v.map(String) : [])
const str = (v: unknown): string => (typeof v === 'string' ? v : v == null ? '' : String(v))

function Chapter({ n, title, question, icon: Icon, children, details, detailsLabel }: { n: number; title: string; question: string; icon: LucideIcon; children: ReactNode; details: ReactNode; detailsLabel: string }) {
  return (
    <section className="rounded-xl border border-slate-800 bg-slate-900/70 p-4" aria-label={title}>
      <header className="flex items-center gap-3">
        <span className="flex h-8 w-8 shrink-0 items-center justify-center rounded-full bg-sky-500/15 text-sm font-bold text-sky-300">{n}</span>
        <div>
          <h3 className="flex items-center gap-2 text-base font-semibold text-slate-100">
            <Icon size={16} className="text-sky-400" aria-hidden /> {title}
          </h3>
          <p className="text-xs text-slate-500">{question}</p>
        </div>
      </header>
      <div className="mt-3 space-y-2 text-sm text-slate-300">{children}</div>
      <Details summary={`Details: ${detailsLabel}`}>{details}</Details>
    </section>
  )
}

const Chip = ({ children }: { children: ReactNode }) => <span className="rounded bg-slate-800 px-1.5 py-0.5 font-mono text-xs text-slate-300">{children}</span>

/** One incident told as a story: what happened, why, what we did, and the proof. Technical panels sit in collapsed Details. */
export default function IncidentStory({ incident, decisions, simulations = null }: { incident: Incident; decisions: AgentDecision[]; simulations?: SimReport[] | null }) {
  const round = storyRound(decisions)
  const cur = decisions.filter((d) => d.round === round)
  const last = (agent: string, gate?: boolean) => cur.filter((d) => d.agent === agent && (gate === undefined || (d.output.gate === 'retry') === gate)).at(-1)
  const diagnosis = last('diagnosis')
  const planning = last('planning')
  const safety = last('safety', false)
  const recovery = last('recovery')
  const verification = last('verification')
  const named = arr(diagnosis?.output.candidates)[0]
  const rootName = rootCauseOf(incident, decisions)
  const top = named
    ? { service: str(named.service), reason: str(named.reason), evidence_ids: strs(named.evidence_ids) }
    : incident.root_cause_candidates.find((c) => c.service === rootName) ?? incident.root_cause_candidates[0]
  const allUncertainties = strs(diagnosis?.output.uncertainties)
  const recurrence = allUncertainties.filter((u) => /^Recurr/.test(u)) // honest notes: a restart that returns a leaked resource does not remove the leak; an incident that came back
  const uncertainties = allUncertainties.filter((u) => !/^Recurr/.test(u))
  const checks = arr(safety?.output.checks)
  const reasons = strs(safety?.output.reasons)
  const vChecks = arr(verification?.output.checks)
  const steps = derivePipeline(incident, decisions, { simulations })
  const first = incident.service_first_seen ?? {}
  const multi = incident.faults.length > 1

  return (
    <div className="space-y-3">
      <Pipeline steps={steps} />

      <Chapter n={1} icon={Eye} title="What happened" question="What broke, and when did we notice?" detailsLabel="all symptoms and when each service first failed"
        details={
          <>
            <ul className="list-disc space-y-0.5 pl-5 text-sm text-slate-300">{incident.symptoms.map((s, i) => <li key={i}>{s}</li>)}</ul>
            <ul className="text-xs text-slate-400">
              {Object.entries(first).sort((a, b) => a[1].localeCompare(b[1])).map(([svc, t]) => (
                <li key={svc}><Chip>{svc}</Chip> first failed {fmtTime(t)}</li>
              ))}
            </ul>
          </>
        }>
        <p>
          Detected {fmtDateTime(incident.detected_at)} <span className="text-slate-500">({ago(incident.detected_at)})</span>. {incident.affected_services.length} service{incident.affected_services.length === 1 ? '' : 's'} affected:
        </p>
        <div className="flex flex-wrap gap-1.5">{incident.affected_services.map((s) => <Chip key={s}>{s}</Chip>)}</div>
        {incident.symptoms.slice(0, 2).map((s, i) => <p key={i} className="text-slate-400">• {s}</p>)}
        {incident.symptoms.length > 2 && <p className="text-xs text-slate-500">+ {incident.symptoms.length - 2} more symptoms in Details</p>}
      </Chapter>

      <Chapter n={2} icon={HelpCircle} title="Why it happened" question="What is the root cause, and what is the evidence?" detailsLabel="root-cause reasoning, faults, cross-system learning, traces, similar incidents"
        details={
          <>
            <RcaPanel incident={incident} />
            <Faults incident={incident} />
            <CrossSystem incident={incident} />
            <Traces systemId={incident.system_id} incidentId={incident.incident_id} />
            <SimilarIncidentsCard incidentId={incident.incident_id} />
          </>
        }>
        {multi ? (
          <>
            <p>{incident.faults.length} independent faults were found:</p>
            <ul className="space-y-1">{incident.faults.map((f) => <li key={f.fault_id}><Chip>{f.root_cause}</Chip> <span className="text-slate-400">{f.evidence_ids.length} evidence</span> <Badge tone={f.status === 'recovered' ? 'ok' : f.status === 'failed' ? 'bad' : 'mute'}>{f.status.replace('_', ' ')}</Badge></li>)}</ul>
          </>
        ) : top ? (
          <>
            <p>The root cause is <Chip>{top.service}</Chip> <span className="text-slate-500">· {top.evidence_ids.length} piece{top.evidence_ids.length === 1 ? '' : 's'} of evidence</span>
              {diagnosis?.output.source === 'fallback' && <> <Badge tone="warn">rule-based fallback</Badge></>}</p>
            <p className="text-slate-400">{top.reason}</p>
          </>
        ) : (
          <p className="text-slate-400">{diagnosis ? 'The diagnosis did not name a root cause.' : 'The Diagnosis agent is still collecting evidence.'}</p>
        )}
        {recurrence.map((u, i) => <p key={i} className="rounded-md border border-amber-500/30 bg-amber-500/5 px-2 py-1 text-xs text-amber-200"><b>{u.startsWith('Recurring') ? 'Recurring incident.' : 'It can come back.'}</b> {u.replace(/^Recurr\w+( incident| risk)?:\s*/, '')}</p>)}
        {uncertainties.length > 0 && <p className="text-xs text-amber-300/80">Uncertain: {uncertainties[0]}{uncertainties.length > 1 ? ` (+${uncertainties.length - 1})` : ''}</p>}
      </Chapter>

      <Chapter n={3} icon={Wrench} title="What we did" question="Which action was chosen, who approved it, was it applied?" detailsLabel="strategy comparison, simulation, adaptive recovery, agent timeline, run history"
        details={
          <>
            <Strategy incident={incident} />
            <AdaptiveRecovery incident={incident} />
            <Simulation incident={incident} />
            <Timeline incident={incident} decisions={decisions} />
            <RunCard incidentId={incident.incident_id} />
          </>
        }>
        {steps.find((s) => s.stage === 'planning')?.state === 'pending' ? (
          <p className="text-slate-400">Nothing yet: the agents have not reached a recovery plan.</p>
        ) : (
          <ul className="space-y-1.5">
            <li><b className="text-slate-100">Plan:</b> {steps.find((s) => s.stage === 'planning')?.summary.replace(/^Proposed: /, '') || '—'}{planning && arr(planning.output.options).length > 1 ? <span className="text-slate-500"> (chosen from {arr(planning.output.options).length} options)</span> : null}</li>
            <li><b className="text-slate-100">Safety:</b> {steps.find((s) => s.stage === 'safety')?.summary || '—'}{checks.length > 0 && <span className="text-slate-500"> · {checks.filter((c) => c.passed).length}/{checks.length} rules passed</span>}{reasons.length > 1 && <span className="text-slate-500"> (+{reasons.length - 1} more reasons)</span>}</li>
            <li><b className="text-slate-100">Recovery:</b> {steps.find((s) => s.stage === 'recovery')?.summary || 'not executed'}{recovery?.output.detail ? <span className="text-slate-500"> · {str(recovery.output.detail)}</span> : null}</li>
            {round > 1 && <li className="text-xs text-amber-300/80">{round} analysis rounds: an earlier fix was not verified, so the agents re-diagnosed.</li>}
          </ul>
        )}
      </Chapter>

      <Chapter n={4} icon={FileCheck2} title="The proof" question="How do we know it is really fixed?" detailsLabel="SLO and queue checks, every verification check"
        details={
          <>
            <SloRecovery incident={incident} />
            <AsyncRecovery incident={incident} />
            {vChecks.length > 0 && (
              <ul className="space-y-0.5 text-xs text-slate-300">
                {vChecks.map((c, i) => <li key={i}><Badge tone={c.healthy ? 'ok' : 'bad'}>{c.healthy ? 'healthy' : 'failing'}</Badge> {fmtTime(str(c.checked_at))} {strs(c.problems).join('; ')}</li>)}
              </ul>
            )}
          </>
        }>
        {verification ? (
          <>
            <p><Badge tone={verification.output.verified ? 'ok' : 'bad'}>{verification.output.verified ? 'verified' : 'not verified'}</Badge> {str(verification.output.summary)}</p>
            <p className="text-xs text-slate-500">Verification re-runs the system&apos;s real transaction instead of trusting that the command worked.</p>
          </>
        ) : (
          <p className="text-slate-400">{steps.find((s) => s.stage === 'verification')?.state === 'skipped' ? 'No fix was applied, so there was nothing to verify.' : 'Not verified yet.'}</p>
        )}
      </Chapter>
    </div>
  )
}
