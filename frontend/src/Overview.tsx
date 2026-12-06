import { Activity, BadgeCheck, FlaskConical, ServerCog, ShieldAlert, Siren, Timer, ArrowRight, Brain } from 'lucide-react'
import { useMemo } from 'react'
import { api, type Incident, type SystemConfig, type SystemStatus } from './api'
import { storyRound } from './agentPipeline'
import AiStatus from './AiStatus'
import { ago, fmtSeconds } from './format'
import { HEALTH, systemHealthy } from './health'
import { LivePipeline } from './Pipeline'
import { buildHash } from './route'
import { outcomeOf } from './outcome'
import { Badge, Card, Empty, ErrorNote, Skeleton, SkeletonCard, Stat } from './ui'
import { TONE_TEXT, TONE_PANEL } from './tones'
import { usePoll } from './usePoll'

const POLL_MS = 4000

/** Seconds from the first sign of the failure to the passing verification (None when it is not in the records). */
function recoverySeconds(incident: Incident, verifiedAt: string | undefined): number | null {
  if (!verifiedAt) return null
  const first = Math.min(...[incident.detected_at, ...Object.values(incident.service_first_seen ?? {})].map((t) => new Date(t).getTime()))
  const s = (new Date(verifiedAt).getTime() - first) / 1000
  return Number.isFinite(s) && s >= 0 ? s : null
}

function SystemCard({ system, status, incidents }: { system: SystemConfig; status: SystemStatus | undefined; incidents: Incident[] }) {
  const open = incidents.find((i) => i.system_id === system.system_id && i.status === 'open')
  const healthy = status ? systemHealthy(status) : null
  const failing = status?.services.filter((s) => s.state === 'unhealthy' || s.state === 'unreachable').length ?? 0
  const tone = healthy == null ? 'mute' : healthy ? 'ok' : 'bad'
  return (
    <a
      href={buildHash('live', 'overview', { system: system.system_id })}
      className={`group block rounded-xl border bg-slate-900/70 p-4 shadow-lg shadow-black/20 transition hover:border-sky-500/60 hover:bg-slate-900 ${healthy === false ? 'border-red-500/60' : 'border-slate-800'}`}
    >
      <div className="flex items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="truncate text-base font-semibold text-slate-100">{system.name}</div>
          <div className="truncate text-xs text-slate-500">{system.system_id}</div>
        </div>
        <ArrowRight size={16} className="mt-1 shrink-0 text-slate-600 transition group-hover:translate-x-0.5 group-hover:text-sky-400" />
      </div>
      {status ? (
        <>
          <div className={`mt-3 flex items-center gap-2 text-sm font-medium ${TONE_TEXT[tone]}`}>
            <span className={`h-2.5 w-2.5 rounded-full ${healthy ? 'bg-emerald-400' : 'animate-pulse bg-red-500'}`} />
            {healthy ? 'Healthy' : `${failing} service${failing === 1 ? '' : 's'} failing`}
          </div>
          <div className="mt-2 flex flex-wrap gap-1" aria-label="Services">
            {status.services.map((s) => (
              <span key={s.service_id} title={`${s.service_id}: ${HEALTH[s.state].label}`} className={`h-2.5 w-2.5 rounded-sm ${HEALTH[s.state].dot}`} />
            ))}
          </div>
          <div className="mt-3 flex flex-wrap items-center gap-2 text-xs text-slate-400">
            <span>
              {status.services.length} services · check {status.verification_ok === false ? 'failing' : status.verification_ok ? 'passing' : '—'}
            </span>
            {open && <Badge tone="bad">open {open.incident_id}</Badge>}
          </div>
        </>
      ) : (
        <div className="mt-3 space-y-2">
          <Skeleton className="h-4 w-1/2" />
          <Skeleton className="h-3 w-3/4" />
        </div>
      )}
    </a>
  )
}

function LatestIncident({ incident, system }: { incident: Incident; system: SystemConfig | undefined }) {
  const { data: decisions } = usePoll(() => api.decisions(incident.incident_id), POLL_MS, `ov-dec-${incident.incident_id}`, { live: true })
  const outcome = outcomeOf(decisions, incident)
  return (
    <Card
      title="Latest incident"
      icon={Siren}
      right={
        <a className="inline-flex items-center gap-1 text-sm text-sky-400 hover:underline" href={buildHash('live', 'incidents', { system: incident.system_id, incident: incident.incident_id })}>
          Open the story <ArrowRight size={14} />
        </a>
      }
    >
      <div className={`mb-3 flex flex-wrap items-center gap-x-3 gap-y-1 rounded-lg border px-3 py-2 ${TONE_PANEL[outcome.tone]}`}>
        <span className="font-mono text-sm font-semibold text-slate-100">{incident.incident_id}</span>
        <span className="text-sm text-slate-300">{system?.name ?? incident.system_id}</span>
        <span className="text-xs text-slate-500">{ago(incident.detected_at)}</span>
        <span className={`ml-auto text-sm font-semibold ${TONE_TEXT[outcome.tone]}`}>{outcome.label}</span>
      </div>
      <LivePipeline incidentId={incident.incident_id} />
    </Card>
  )
}

export default function Overview() {
  const systems = usePoll(api.systems, 5000, 'ov-systems')
  const statuses = usePoll(systems.data ? () => Promise.all(systems.data!.map((s) => api.status(s.system_id))) : null, POLL_MS, 'ov-status', { live: true })
  const incidents = usePoll(api.incidentsAll, POLL_MS, 'ov-incidents', { live: true })
  const experiments = usePoll(api.experimentSummary, 60000, 'ov-experiments')

  const list = incidents.data
  const verified = useMemo(() => list?.filter((i) => i.verification_status === 'passed' || i.recovery_state === 'FULLY_RECOVERED') ?? [], [list])
  const lastRecovered = verified[0] ?? null // the list is newest first
  const recDecisions = usePoll(lastRecovered ? () => api.decisions(lastRecovered.incident_id) : null, 15000, `ov-rec-${lastRecovered?.incident_id}`)
  const verifiedAt = recDecisions.data ? recDecisions.data.filter((d) => d.agent === 'verification' && d.output.verified === true && d.round === storyRound(recDecisions.data!)).at(-1)?.created_at : undefined
  const lastRecoveryS = lastRecovered ? recoverySeconds(lastRecovered, verifiedAt) : null

  const statusOf = new Map(statuses.data?.map((s) => [s.system_id, s]))
  const healthyCount = statuses.data?.filter(systemHealthy).length
  const open = list?.filter((i) => i.status === 'open') ?? []
  const cmp = experiments.data?.comparison
  const apiError = systems.error ?? incidents.error

  return (
    <div className="space-y-5">
      {apiError && <ErrorNote>API error: {apiError}. Is the backend running on port 8000? Retrying…</ErrorNote>}

      <div className="grid grid-cols-2 gap-3 lg:grid-cols-3 xl:grid-cols-6">
        <Stat
          icon={ServerCog}
          label="Healthy systems"
          value={healthyCount == null || !systems.data ? <Skeleton className="h-9 w-16" /> : `${healthyCount} / ${systems.data.length}`}
          sub={healthyCount != null && systems.data && healthyCount < systems.data.length ? 'some are failing right now' : 'all services answering'}
          tone={healthyCount == null || !systems.data ? 'mute' : healthyCount === systems.data.length ? 'ok' : 'bad'}
          help="A system counts as healthy when none of its services is failing and its end-to-end transaction passes."
        />
        <Stat
          icon={Siren}
          label="Open incidents"
          value={list ? open.length : <Skeleton className="h-9 w-12" />}
          sub={list ? (open.length ? open.map((i) => i.incident_id).join(', ') : 'nothing to fix') : undefined}
          tone={!list ? 'mute' : open.length ? 'bad' : 'ok'}
        />
        <Stat
          icon={Timer}
          label="Last recovery"
          value={!list ? <Skeleton className="h-9 w-16" /> : lastRecoveryS != null ? fmtSeconds(lastRecoveryS) : '—'}
          sub={lastRecovered ? `${lastRecovered.incident_id} · failure to verified fix` : 'no verified recovery yet'}
          tone={lastRecoveryS != null ? 'info' : 'mute'}
          help="Time from the first sign of the failure to the moment the verification (a real transaction) passed."
        />
        <Stat
          icon={BadgeCheck}
          label="Verified recoveries"
          value={list ? verified.length : <Skeleton className="h-9 w-12" />}
          sub={list ? `of ${list.length} incident${list.length === 1 ? '' : 's'}` : undefined}
          tone={verified.length ? 'ok' : 'mute'}
          help="Incidents whose fix was confirmed by the Verification agent running the real transaction again."
        />
        <Stat
          icon={ShieldAlert}
          label="False “recovered”"
          value={cmp ? `${cmp.multi_agent.false_claims.k} / ${cmp.multi_agent.false_claims.n}` : <Skeleton className="h-9 w-16" />}
          sub={cmp ? `in experiments · baseline ${cmp.baseline.false_claims.k}/${cmp.baseline.false_claims.n}` : undefined}
          tone={cmp ? (cmp.multi_agent.false_claims.k === 0 ? 'ok' : 'bad') : 'mute'}
          help="Measured in the fault experiments: how often the system claimed “recovered” while it was still broken. Target: 0."
        />
        <Stat icon={Brain} label="AI status" value={<span className="text-base"><AiStatus bare /></span>} sub="language model behind the agents" />
      </div>

      <section aria-label="Systems">
        <h2 className="mb-2 flex items-center gap-2 text-sm font-semibold uppercase tracking-wide text-slate-300">
          <Activity size={16} className="text-sky-400" /> Systems
        </h2>
        {systems.data ? (
          <div className="grid gap-3 md:grid-cols-3">
            {systems.data.map((s) => (
              <SystemCard key={s.system_id} system={s} status={statusOf.get(s.system_id)} incidents={list ?? []} />
            ))}
          </div>
        ) : (
          <div className="grid gap-3 md:grid-cols-3">
            <SkeletonCard />
            <SkeletonCard />
            <SkeletonCard />
          </div>
        )}
      </section>

      <div className="grid gap-4 xl:grid-cols-[1fr_340px]">
        {list === null ? (
          <SkeletonCard lines={4} />
        ) : list[0] ? (
          <LatestIncident incident={list[0]} system={systems.data?.find((s) => s.system_id === list[0].system_id)} />
        ) : (
          <Card title="Latest incident" icon={Siren}>
            <Empty icon={Siren} title="No incidents yet">The agents are watching. Start a fault in the Chaos Lab to see them work.</Empty>
          </Card>
        )}

        <Card title="The evidence" icon={FlaskConical}>
          {cmp ? (
            <div className="space-y-3">
              <div className="text-3xl font-bold tracking-tight text-emerald-300">
                {cmp.multi_agent.rca_top1.percent ?? '—'} <span className="text-lg font-medium text-slate-500">vs {cmp.baseline.rca_top1.percent ?? '—'}</span>
              </div>
              <p className="text-sm text-slate-300">
                Agents named the right root cause first in {cmp.multi_agent.rca_top1.k}/{cmp.multi_agent.rca_top1.n} runs, the baseline in {cmp.baseline.rca_top1.k}/{cmp.baseline.rca_top1.n}.
                False “recovered” claims: {cmp.multi_agent.false_claims.k}/{cmp.multi_agent.false_claims.n} vs {cmp.baseline.false_claims.k}/{cmp.baseline.false_claims.n}.
              </p>
              <a className="inline-flex items-center gap-1 text-sm text-sky-400 hover:underline" href={buildHash('experiments')}>
                See all experiments <ArrowRight size={14} />
              </a>
            </div>
          ) : experiments.error ? (
            <Empty icon={FlaskConical} title="Experiment results are not available">{experiments.error}</Empty>
          ) : (
            <div className="space-y-2">
              <Skeleton className="h-9 w-40" />
              <Skeleton className="h-3" />
              <Skeleton className="h-3 w-2/3" />
            </div>
          )}
        </Card>
      </div>
    </div>
  )
}
