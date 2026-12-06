import { Suspense, lazy, useMemo, useState } from 'react'
import { api } from './api'
import Approvals from './Approvals'
import { activeFaults } from './faultState'
import Incidents from './Incidents'
import Slo from './Slo'
import AsyncPanel from './AsyncPanel'
import { OrchestrationStrip } from './Orchestration'
import Traces from './Traces'
import { fmtTime } from './format'
import { HEALTH } from './health'
import { Badge, Card } from './ui'
import { usePoll } from './usePoll'

// The chart and graph libraries are large: load them as separate chunks so the page shell appears at once.
const Charts = lazy(() => import('./Charts'))
const Topology = lazy(() => import('./Topology'))

const POLL_MS = 3000
const CHART_POLL_MS = 10000

export default function LiveSystem() {
  const [chosenId, setChosenId] = useState<string | null>(null)
  const [minutes, setMinutes] = useState(() => {
    const m = Number(new URLSearchParams(window.location.search).get('minutes'))
    return [15, 60, 180].includes(m) ? m : 15
  })

  // Every loop keeps retrying, so the page recovers on its own when the backend is started (or
  // restarted) after the dashboard; data is cleared while the API is unreachable.
  const { data: systems, error: systemsError } = usePoll(api.systems, POLL_MS, 'systems')
  const system = systems?.find((s) => s.system_id === chosenId) ?? systems?.[0] ?? null
  const id = system?.system_id ?? null

  const { data: status, error: statusError } = usePoll(id ? () => api.status(id) : null, POLL_MS, `status-${id}`)
  const { data: incidents, error: incidentsError } = usePoll(id ? () => api.incidents(id) : null, POLL_MS, `incidents-${id}`)
  const { data: history, error: historyError } = usePoll(id ? () => api.history(id, minutes) : null, CHART_POLL_MS, `history-${id}-${minutes}`)

  const health = useMemo(() => new Map(status?.services.map((s) => [s.service_id, s])), [status])
  const openIncident = incidents?.find((i) => i.status === 'open') ?? null
  const incidentIds = useMemo(() => incidents?.map((i) => i.incident_id) ?? [], [incidents])
  const apiError = systemsError ?? statusError ?? incidentsError

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center justify-end gap-3">
          {systems && systems.length > 1 && (
            <select
              value={id ?? ''}
              onChange={(e) => setChosenId(e.target.value)}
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
      </div>

      {apiError && (
        <div className="rounded-lg border border-red-500/50 bg-red-500/10 px-4 py-3 text-sm text-red-200">
          API error: {apiError}. Is the backend running on port 8000? Retrying every {POLL_MS / 1000}s…
        </div>
      )}

      <OrchestrationStrip incidentIds={incidentIds} />
      <Approvals incidentIds={incidentIds} />

      {system && (
        <>
          <Card
            title={
              <>
                {system.name} <span className="font-normal normal-case text-slate-500">· {system.system_id}</span>
              </>
            }
            right={
              <div className="flex items-center gap-2 text-xs text-slate-400">
                {openIncident && <Badge tone="bad">open incident {openIncident.incident_id}</Badge>}
                {status && <span>checked {fmtTime(status.checked_at)}</span>}
              </div>
            }
          >
            {system.description && <p className="mb-3 text-sm text-slate-400">{system.description}</p>}
            <div className="rounded-lg border border-slate-800 bg-slate-950/50">
              <Suspense fallback={<p className="p-4 text-sm text-slate-400">Loading topology…</p>}>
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
              <span className="inline-flex items-center gap-1.5">
                <span className="h-2 w-2 rounded-full ring-2 ring-amber-400" /> affected by the open incident
              </span>
              <span className="inline-flex items-center gap-1.5">
                <span className="h-2 w-2 rounded-full ring-2 ring-red-500" /> Diagnosis root cause #1
              </span>
            </div>
          </Card>

          <Card title="Performance" right={
              <div className="flex items-center gap-1 text-xs">
                {[15, 60, 180].map((m) => (
                  <button
                    key={m}
                    onClick={() => setMinutes(m)}
                    className={`rounded px-2 py-1 ${m === minutes ? 'bg-sky-500/20 text-sky-300' : 'text-slate-400 hover:text-slate-200'}`}
                  >
                    {m < 60 ? `${m} min` : `${m / 60} h`}
                  </button>
                ))}
              </div>
            }>
            {history ? (
              <Suspense fallback={<p className="text-sm text-slate-400">Loading charts…</p>}>
                <Charts history={history} monitoring={system.monitoring} />
              </Suspense>
            ) : (
              <p className="text-sm text-slate-400">
                {historyError ? `Metrics unavailable: ${historyError}` : 'Loading metrics…'}
              </p>
            )}
          </Card>

          <AsyncPanel key={`async-${system.system_id}`} systemId={system.system_id} />
          <Slo key={system.system_id} systemId={system.system_id} />

          <Traces systemId={system.system_id} />
          <Incidents incidents={incidents ?? []} />
        </>
      )}
    </div>
  )
}
