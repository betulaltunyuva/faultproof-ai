import { Check, Loader2, Minus, ShieldAlert, X } from 'lucide-react'
import { useEffect, useRef, useState } from 'react'
import { api, type AgentDecision, type Incident } from './api'
import { derivePipeline, pipelineTiming, STAGE_LABEL, STEP_TONE, STEP_WORD, type PipelineStep } from './agentPipeline'
import { Skeleton } from './ui'
import { TONE_TEXT } from './tones'
import { usePoll } from './usePoll'

const BOX: Record<string, string> = {
  ok: 'border-emerald-500/40 bg-emerald-500/5',
  bad: 'border-red-500/60 bg-red-500/10',
  warn: 'border-amber-500/50 bg-amber-500/10',
  info: 'border-sky-500/60 bg-sky-500/10 shadow-[0_0_18px_rgba(14,165,233,0.25)]',
  mute: 'border-slate-800 bg-slate-950/40',
}
const BAR: Record<string, string> = { ok: 'bg-emerald-500/60', bad: 'bg-red-500/70', warn: 'bg-amber-500/70', info: 'bg-sky-500/70', mute: 'bg-slate-700' }

function StateIcon({ step }: { step: PipelineStep }) {
  const cls = `shrink-0 ${TONE_TEXT[STEP_TONE(step)]}`
  if (step.state === 'running') return <Loader2 size={14} className={`${cls} animate-spin`} aria-hidden />
  if (step.state === 'ok') return <Check size={14} className={cls} aria-hidden />
  if (step.state === 'failed') return step.blocked ? <ShieldAlert size={14} className={cls} aria-hidden /> : <X size={14} className={cls} aria-hidden />
  return <Minus size={14} className="shrink-0 text-slate-600" aria-hidden />
}

const fmtDur = (s: number | null) => (s == null ? '' : s < 10 ? `${s.toFixed(1)} s` : s < 120 ? `${Math.round(s)} s` : `${Math.floor(s / 60)} min ${Math.round(s % 60)} s`)

/** The agents (and the sandbox simulation) as a strip (a column on narrow screens): state, time taken and a one-line result for each. */
export function Pipeline({ steps, compact = false }: { steps: PipelineStep[]; compact?: boolean }) {
  const timing = pipelineTiming(steps)
  const running = steps.some((s) => s.state === 'running')
  const isLongest = (s: PipelineStep) => !running && timing?.longest === s
  return (
    <div>
      <ol className="grid gap-2 sm:grid-cols-2 md:grid-cols-4 xl:grid-cols-7" aria-label="Agent pipeline">
        {steps.map((s) => {
          const tone = STEP_TONE(s)
          const word = s.blocked ? 'Blocked' : STEP_WORD[s.state]
          return (
            <li key={s.stage} className={`relative overflow-hidden rounded-lg border p-2.5 transition-colors ${BOX[tone]} ${s.state === 'skipped' ? 'opacity-60' : ''}`} aria-label={`${STAGE_LABEL[s.stage]}: ${word}`}>
              <span className={`absolute inset-x-0 top-0 h-0.5 ${BAR[tone]} ${s.state === 'running' ? 'animate-pulse' : ''}`} />
              <div className="truncate text-sm font-semibold text-slate-100" title={STAGE_LABEL[s.stage]}>{STAGE_LABEL[s.stage]}</div>
              <div className="mt-1 flex items-center gap-1.5 text-xs">
                <StateIcon step={s} />
                <span className={TONE_TEXT[tone]}>{word}</span>
                {s.durationS != null && s.state !== 'skipped' && (
                  <span className={`tabular-nums ${isLongest(s) ? 'font-semibold text-amber-300' : 'text-slate-500'}`} title={isLongest(s) ? 'The longest step of this recovery' : undefined}>
                    {fmtDur(s.durationS)}
                  </span>
                )}
              </div>
              {!compact && <p className="mt-1.5 min-h-8 break-words text-xs leading-snug text-slate-300">{s.summary || (s.state === 'pending' ? '' : s.state === 'skipped' ? 'Not reached' : '')}</p>}
            </li>
          )
        })}
      </ol>
      {timing && (
        <p className="mt-2 text-xs text-slate-400" aria-label="Pipeline timing">
          {running ? 'Elapsed so far' : 'Total of the steps'}: <span className="font-semibold tabular-nums text-slate-200">{fmtDur(timing.totalS)}</span>
          {!running && timing.longest && (
            <>
              {' '}· longest: <span className="font-semibold text-amber-300">{STAGE_LABEL[timing.longest.stage]}</span> ({fmtDur(timing.longest.durationS)})
            </>
          )}
        </p>
      )}
    </div>
  )
}

export function PipelineSkeleton() {
  return (
    <div className="grid gap-2 sm:grid-cols-2 md:grid-cols-4 xl:grid-cols-7" role="status" aria-label="Loading agent pipeline">
      {Array.from({ length: 7 }, (_, i) => (
        <Skeleton key={i} className="h-24" />
      ))}
    </div>
  )
}

/** Re-renders every second while a step is running so its elapsed time ticks. */
function useNow(active: boolean): number {
  const [now, setNow] = useState(() => Date.now())
  useEffect(() => {
    if (!active) return
    const id = setInterval(() => setNow(Date.now()), 1000)
    return () => clearInterval(id)
  }, [active])
  return now
}

/**
 * The live pipeline of one incident. With no incident yet (a fault was just injected) the first step shows
 * the system being watched; `ended` says nothing more will happen.
 */
export function LivePipeline({
  incidentId,
  detectionS = null,
  ended = false,
  compact = false,
  onIncident,
}: {
  incidentId: string | null
  detectionS?: number | null
  ended?: boolean
  compact?: boolean
  onIncident?: (incident: Incident, decisions: AgentDecision[]) => void
}) {
  const inc = usePoll(incidentId ? () => api.incident(incidentId) : null, 3000, `pl-inc-${incidentId}`, { live: true })
  const dec = usePoll(incidentId ? () => api.decisions(incidentId) : null, 3000, `pl-dec-${incidentId}`, { live: true })
  const sim = usePoll(incidentId ? () => api.incidentSimulations(incidentId) : null, 3000, `pl-sim-${incidentId}`, { live: true })
  const incident = inc.data
  const decisions = dec.data
  const report = useRef(onIncident)
  useEffect(() => {
    report.current = onIncident
  })
  useEffect(() => {
    if (incident && decisions) report.current?.(incident, decisions)
  }, [incident, decisions])
  const loading = incidentId !== null && (incident === null || decisions === null)
  const simulations = sim.error ? [] : sim.data  // no simulation data (e.g. an older backend): the step reads as not used
  const probe = derivePipeline(incident, decisions ?? [], { detectionS, ended, simulations })
  const now = useNow(probe.some((s) => s.state === 'running'))
  if (loading) return inc.error || dec.error ? <p className="text-sm text-red-300">Could not load the agents: {inc.error ?? dec.error}</p> : <PipelineSkeleton />
  return <Pipeline steps={derivePipeline(incident, decisions ?? [], { detectionS, ended, now, simulations })} compact={compact} />
}
