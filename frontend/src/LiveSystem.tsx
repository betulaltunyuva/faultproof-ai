import { Activity, Gauge, LineChart, Network, Route as RouteIcon, ShieldCheck, Siren, type LucideIcon } from 'lucide-react'
import { Suspense, lazy, useMemo, useState } from 'react'
import { api } from './api'
import Approvals from './Approvals'
import AsyncPanel from './AsyncPanel'
import { fmtTime } from './format'
import { activeFaults } from './faultState'
import { HEALTH } from './health'
import Incidents from './Incidents'
import LearnedDetector from './LearnedDetector'
import { OrchestrationStrip } from './Orchestration'
import { LivePipeline } from './Pipeline'
import { buildHash, replaceHash, useRoute } from './route'
import Traces from './Traces'
import { Badge, Card, Empty, ErrorNote, Skeleton, SkeletonCard } from './ui'
import { usePoll } from './usePoll'

// The chart and graph libraries are large: load them as separate chunks so the page shell appears at once.
const Charts = lazy(() => import('./Charts'))
const Topology = lazy(() => import('./Topology'))
const Slo = lazy(() => import('./Slo'))

const POLL_MS = 3000
const CHART_POLL_MS = 10000

const SUBS: { id: string; label: string; icon: LucideIcon }[] = [
  { id: 'overview', label: 'Overview', icon: Network },
  { id: 'performance', label: 'Performance', icon: LineChart },
  { id: 'slo', label: 'SLO', icon: Gauge },
  { id: 'traces', label: 'Traces', icon: RouteIcon },
  { id: 'incidents', label: 'Incidents', icon: Siren },
]

export default function LiveSystem() {
  const route = useRoute()
  const sub = SUBS.some((s) => s.id === route.sub) ? route.sub : 'overview'
  const [minutes, setMinutes] = useState(() => {
    const m = Number(new URLSearchParams(window.location.search).get('minutes'))
    return [15, 60, 180].includes(m) ? m : 15
  })

  // Every loop keeps retrying, so the page recovers on its own when the backend is started (or
  // restarted) after the dashboard; data is cleared while the API is unreachable.
  const { data: systems, error: systemsError } = usePoll(api.systems, POLL_MS, 'systems')
  const system = systems?.find((s) => s.system_id === route.params.system) ?? systems?.[0] ?? null
  const id = system?.system_id ?? null

  const { data: status, error: statusError } = usePoll(id ? () => api.status(id) : null, POLL_MS, `status-${id}`, { live: true })
  const { data: incidents, error: incidentsError } = usePoll(id ? () => api.incidents(id) : null, POLL_MS, `incidents-${id}`, { live: true })
  const { data: history, error: historyError } = usePoll(id && sub === 'performance' ? () => api.history(id, minutes) : null, CHART_POLL_MS, `history-${id}-${minutes}`)

  const health = useMemo(() => new Map(status?.services.map((s) => [s.service_id, s])), [status])
  const openIncident = incidents?.find((i) => i.status === 'open') ?? null
  const incidentIds = useMemo(() => incidents?.map((i) => i.incident_id) ?? [], [incidents])
  const apiError = systemsError ?? statusError ?? incidentsError
  const go = (nextSub: string, params: Record<string, string | null | undefined> = {}) => replaceHash(buildHash('live', nextSub, { system: id, ...params }))

  return (
    <div className="space-y-4">
      {apiError && <ErrorNote>API error: {apiError}. Is the backend running on port 8000? Retrying every {POLL_MS / 1000}s…</ErrorNote>}

      <div className="flex flex-wrap items-center gap-3">
        {systems && systems.length > 1 && (
          <select
            value={id ?? ''}
            onChange={(e) => go(sub, { system: e.target.value, incident: null })}
            aria-label="System"
            className="rounded-md border border-slate-700 bg-slate-900 px-2 py-1.5 text-sm text-slate-200"
          >
            {systems.map((s) => (
              <option key={s.system_id} value={s.system_id}>
                {s.name}
              </option>
            ))}
          </select>
        )}
        {status && (
          <div
            className={`flex items-center gap-2 rounded-lg border px-3 py-1.5 text-sm ${
              status.verification_ok ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-200' : 'border-red-500/50 bg-red-500/10 text-red-200'
            }`}
          >
            <span className={`h-2.5 w-2.5 rounded-full ${status.verification_ok ? 'bg-emerald-400' : 'animate-pulse bg-red-500'}`} />
            <span className="font-medium">{status.verification_ok ? 'End-to-end check passing' : 'End-to-end check failing'}</span>
            <span className="text-xs opacity-70">
              HTTP {status.verification_status ?? '—'}
              {status.verification_latency_ms != null && ` · ${Math.round(status.verification_latency_ms)} ms`}
            </span>
          </div>
        )}
        {openIncident && openIncident.faults.length > 0 && (
          <Badge tone={activeFaults(openIncident).length ? 'warn' : 'ok'}>
            {activeFaults(openIncident).length} active fault(s) of {openIncident.faults.length}
            {openIncident.recovery_state ? ` · ${openIncident.recovery_state.replace(/_/g, ' ').toLowerCase()}` : ''}
          </Badge>
        )}
        {status && <span className="ml-auto text-xs text-slate-500">checked {fmtTime(status.checked_at)}</span>}
      </div>

      <Approvals incidentIds={incidentIds} />

      <nav className="flex gap-1 overflow-x-auto border-b border-slate-800" aria-label="Live system sections">
        {SUBS.map((s) => {
          const Icon = s.icon
          const active = s.id === sub
          return (
            <a
              key={s.id}
              href={buildHash('live', s.id, { system: id })}
              aria-current={active ? 'page' : undefined}
              className={`-mb-px inline-flex shrink-0 items-center gap-1.5 border-b-2 px-3 py-2 text-sm font-medium transition ${active ? 'border-sky-400 text-sky-300' : 'border-transparent text-slate-400 hover:text-slate-200'}`}
            >
              <Icon size={15} aria-hidden /> {s.label}
              {s.id === 'incidents' && incidents && incidents.length > 0 && <span className={`rounded-full px-1.5 text-xs ${openIncident ? 'bg-red-500/20 text-red-300' : 'bg-slate-800 text-slate-400'}`}>{incidents.length}</span>}
            </a>
          )
        })}
      </nav>

      {!system ? (
        systemsError ? null : <SkeletonCard lines={6} />
      ) : sub === 'overview' ? (
        <div className="space-y-4">
          <OrchestrationStrip incidentIds={incidentIds} />
          <Card
            title={<>{system.name} <span className="font-normal normal-case text-slate-500">· {system.system_id}</span></>}
            icon={Activity}
            help={system.description || undefined}
            right={openIncident && <Badge tone="bad">open incident {openIncident.incident_id}</Badge>}
          >
            <div className="rounded-lg border border-slate-800 bg-slate-950/50">
              <Suspense fallback={<Skeleton className="h-[420px]" />}>
                <Topology services={system.services} health={health} incident={openIncident} />
              </Suspense>
            </div>
            <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-slate-400">
              {(Object.keys(HEALTH) as (keyof typeof HEALTH)[]).map((k) => (
                <span key={k} className="inline-flex items-center gap-1.5">
                  <span className={`h-2 w-2 rounded-full ${HEALTH[k].dot}`} />
                  {HEALTH[k].label}
                </span>
              ))}
              <span className="inline-flex items-center gap-1.5"><span className="h-2 w-2 rounded-full ring-2 ring-amber-400" /> affected</span>
              <span className="inline-flex items-center gap-1.5"><span className="h-2 w-2 rounded-full ring-2 ring-red-500" /> root cause #1</span>
            </div>
          </Card>
          {openIncident && (
            <Card
              title={`Agents on ${openIncident.incident_id}`}
              icon={ShieldCheck}
              right={<a className="text-sm text-sky-400 hover:underline" href={buildHash('live', 'incidents', { system: id, incident: openIncident.incident_id })}>Open the story</a>}
            >
              <LivePipeline incidentId={openIncident.incident_id} />
            </Card>
          )}
          <LearnedDetector key={`anomaly-${system.system_id}`} systemId={system.system_id} />
          <AsyncPanel key={`async-${system.system_id}`} systemId={system.system_id} />
        </div>
      ) : sub === 'performance' ? (
        <Card
          title="Performance"
          icon={LineChart}
          right={
            <div className="flex items-center gap-1 text-xs">
              {[15, 60, 180].map((m) => (
                <button key={m} onClick={() => setMinutes(m)} className={`rounded px-2 py-1 ${m === minutes ? 'bg-sky-500/20 text-sky-300' : 'text-slate-400 hover:text-slate-200'}`}>
                  {m < 60 ? `${m} min` : `${m / 60} h`}
                </button>
              ))}
            </div>
          }
        >
          {history ? (
            <Suspense fallback={<Skeleton className="h-64" />}>
              <Charts history={history} monitoring={system.monitoring} />
            </Suspense>
          ) : historyError ? (
            <Empty icon={LineChart} title="Metrics are unavailable">{historyError}</Empty>
          ) : (
            <Skeleton className="h-64" />
          )}
        </Card>
      ) : sub === 'slo' ? (
        <Suspense fallback={<SkeletonCard lines={5} />}>
          <Slo key={system.system_id} systemId={system.system_id} />
        </Suspense>
      ) : sub === 'traces' ? (
        <Traces systemId={system.system_id} />
      ) : (
        <Incidents incidents={incidents ?? []} selectedId={route.params.incident} onSelect={(i) => go('incidents', { incident: i })} />
      )}
    </div>
  )
}
