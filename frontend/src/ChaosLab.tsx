import { FlaskConical, History, Play, Square, Zap } from 'lucide-react'
import { Suspense, lazy, useMemo, useState } from 'react'
import { api, type AgentDecision, type Incident } from './api'
import { rootCauseOf } from './agentPipeline'
import { fmtTime } from './format'
import { OUTCOME } from './labOutcome'
import { FullReport, ResultCard } from './LabResult'
import { LivePipeline } from './Pipeline'
import { Badge, Card, Details, Empty, ErrorNote, Skeleton, SkeletonCard, Tip } from './ui'
import { usePoll } from './usePoll'

const Topology = lazy(() => import('./Topology'))

export default function ChaosLab() {
  const [token, setToken] = useState('')
  const [selected, setSelected] = useState<string | null>(null)
  const [message, setMessage] = useState<string | null>(null)
  const [seen, setSeen] = useState<{ id: string | null; incident: Incident; root: string | null } | null>(null)
  const status = usePoll(api.labStatus, 4000, 'status')
  const scenarios = usePoll(api.labScenarios, 30000, 'scenarios')
  const list = usePoll(api.labExperiments, 4000, 'list', { live: true })
  const systems = usePoll(api.systems, 15000, 'lab-systems')
  const activeId = status.data?.active_experiment ?? null

  // follow whichever experiment is running (also one started from elsewhere) without any click
  const [followed, setFollowed] = useState<string | null>(null)
  if (activeId !== followed) {
    setFollowed(activeId)
    if (activeId) setSelected(activeId)
  }

  const shown = selected ?? list.data?.[0]?.experiment_id ?? null
  const detail = usePoll(shown ? () => api.labExperiment(shown) : null, 2000, `exp:${shown}`, { live: true })
  const d = detail.data
  const system = systems.data?.find((s) => s.system_id === d?.system_id) ?? null
  const sysStatus = usePoll(system ? () => api.status(system.system_id) : null, 3000, `lab-status-${system?.system_id}`, { live: true })
  const health = useMemo(() => new Map(sysStatus.data?.services.map((s) => [s.service_id, s])), [sysStatus.data])
  const incident = seen && seen.id === d?.incident_id ? seen.incident : null
  const root = seen && seen.id === d?.incident_id ? seen.root : null
  const running = d?.status === 'running'

  const start = async (id: string) => {
    setMessage(null)
    try {
      const rec = await api.labStart(id, token || undefined)
      setSelected(rec.experiment_id)
    } catch (e) {
      setMessage((e as Error).message)
    }
  }
  const stop = async (id: string) => {
    setMessage(null)
    try {
      await api.labStop(id, token || undefined)
    } catch (e) {
      setMessage((e as Error).message)
    }
  }

  const enabled = status.data?.enabled
  return (
    <div className="grid gap-4 lg:grid-cols-[340px_1fr]">
      <aside className={`space-y-4 lg:order-none lg:sticky lg:top-4 lg:self-start ${shown ? 'order-2' : ''}`}>
        <Card
          title="Scenarios"
          icon={Zap}
          help="Faults run only on the local demo systems and only from this allow-list. One experiment at a time; the fault is always removed at the end."
          right={<Badge tone={enabled ? 'ok' : 'warn'}>{enabled ? 'enabled' : 'disabled'}</Badge>}
        >
          {status.data && !enabled && <p className="mb-3 text-xs text-amber-300">Starting is disabled: run the backend with FAULTPROOF_CHAOS_LAB=1.</p>}
          {status.data?.token_required && (
            <input
              type="password"
              value={token}
              onChange={(e) => setToken(e.target.value)}
              placeholder="Lab token (X-Lab-Token)"
              aria-label="Lab token"
              className="mb-3 w-full rounded-md border border-slate-700 bg-slate-950 px-3 py-1.5 text-sm"
            />
          )}
          {message && <div className="mb-3"><ErrorNote>{message}</ErrorNote></div>}
          {scenarios.error && <ErrorNote>{scenarios.error}</ErrorNote>}
          {!scenarios.data && !scenarios.error && (
            <div className="space-y-2">
              <Skeleton className="h-14" />
              <Skeleton className="h-14" />
              <Skeleton className="h-14" />
            </div>
          )}
          <ul className="space-y-2 lg:max-h-[calc(100vh-15rem)] lg:overflow-y-auto lg:pr-1">
            {scenarios.data?.map((s) => (
              <li key={s.id} className={`rounded-lg border p-2.5 ${d?.scenario_id === s.id && running ? 'border-sky-500/60 bg-sky-500/10' : 'border-slate-800 bg-slate-950/40'}`}>
                <div className="flex items-center justify-between gap-2">
                  <div className="min-w-0">
                    <div className="text-sm font-medium leading-snug text-slate-100">{s.title}</div>
                    <div className="flex items-center gap-1 text-xs text-slate-500">
                      <span className="truncate">{s.category.replace(/_/g, ' ')} · root cause: {s.root_causes.join(' + ')}</span>
                      {s.description && <Tip text={s.description} align="left" />}
                    </div>
                  </div>
                  <button
                    disabled={!enabled || !s.available || activeId !== null}
                    onClick={() => start(s.id)}
                    aria-label={`Start ${s.title}`}
                    className="inline-flex shrink-0 items-center gap-1 rounded-md bg-sky-500/20 px-2.5 py-1 text-sm font-medium text-sky-300 hover:bg-sky-500/30 disabled:cursor-not-allowed disabled:opacity-40"
                  >
                    <Play size={13} /> Start
                  </button>
                </div>
                {!s.available && <p className="mt-1 text-xs text-amber-300">{s.unavailable_reason}</p>}
              </li>
            ))}
          </ul>
        </Card>

        {list.data && list.data.length > 0 && (
          <Details summary={<span className="inline-flex items-center gap-1.5"><History size={14} /> Past experiments ({list.data.length})</span>}>
            <ul className="-m-1 max-h-72 divide-y divide-slate-800 overflow-auto text-sm">
              {list.data.map((e) => (
                <li key={e.experiment_id}>
                  <button onClick={() => setSelected(e.experiment_id)} className={`flex w-full items-center justify-between gap-2 px-1 py-2 text-left hover:bg-slate-800/40 ${shown === e.experiment_id ? 'bg-slate-800/50' : ''}`}>
                    <span className="min-w-0">
                      <span className="block truncate text-slate-200">{e.scenario_title}</span>
                      <span className="text-xs text-slate-500">{e.experiment_id}</span>
                    </span>
                    <Badge tone={OUTCOME[e.report?.outcome ?? '']?.tone ?? 'info'}>{e.report ? (OUTCOME[e.report.outcome]?.label ?? e.report.outcome) : e.status}</Badge>
                  </button>
                </li>
              ))}
            </ul>
          </Details>
        )}
      </aside>

      <main className="min-w-0 space-y-4">
        {!shown ? (
          <Card><Empty icon={FlaskConical} title="Pick a scenario and press Start">The agents appear here as they detect, diagnose, repair and verify the fault: no need to leave this screen.</Empty></Card>
        ) : !d ? (
          detail.error ? <ErrorNote>Could not load the experiment: {detail.error}</ErrorNote> : <SkeletonCard lines={6} />
        ) : (
          <>
            <Card
              title={d.scenario_title}
              icon={FlaskConical}
              right={
                running ? (
                  <button onClick={() => stop(d.experiment_id)} className="inline-flex items-center gap-1.5 rounded-md bg-red-500/20 px-3 py-1 text-sm text-red-300 hover:bg-red-500/30">
                    <Square size={13} /> Stop and clean up
                  </button>
                ) : (
                  <div className="flex gap-3 text-sm">
                    <a className="text-sky-400 hover:underline" href={`/api/chaos/experiments/${d.experiment_id}/export?format=json`}>JSON</a>
                    <a className="text-sky-400 hover:underline" href={`/api/chaos/experiments/${d.experiment_id}/export?format=csv`}>CSV</a>
                  </div>
                )
              }
            >
              <div className="space-y-4">
                <div className="flex flex-wrap items-center gap-2 text-sm text-slate-400">
                  <Badge tone={running ? 'info' : 'mute'}>{running ? 'running' : d.status}</Badge>
                  <span className="font-mono text-xs text-slate-500">{d.experiment_id}</span>
                  started {fmtTime(d.started_at)}
                  {d.finished_at && <> · finished {fmtTime(d.finished_at)}</>}
                  {d.incident_id && <> · incident {d.incident_id}</>}
                </div>
                {d.report && <ResultCard d={d} />}
                <LivePipeline incidentId={d.incident_id} detectionS={d.report?.mttd_s ?? null} ended={!running} onIncident={(i: Incident, dec: AgentDecision[]) => setSeen({ id: d.incident_id, incident: i, root: rootCauseOf(i, dec) })} />
              </div>
            </Card>

            <Card title="Services" help="Red ring: the root cause the Diagnosis agent named. Amber ring: services affected by the incident. Red animated links: dependencies that are failing.">
              {system ? (
                <div className="rounded-lg border border-slate-800 bg-slate-950/50">
                  <Suspense fallback={<Skeleton className="h-[300px]" />}>
                    <Topology services={system.services} health={health} incident={incident} rootCause={root} height={300} />
                  </Suspense>
                </div>
              ) : (
                <Skeleton className="h-[300px]" />
              )}
            </Card>

            <Details summary="Details: full report and event history">
              <FullReport d={d} />
              <div>
                <h3 className="mb-1 text-xs font-semibold uppercase tracking-wide text-slate-400">Event history ({d.events.length})</h3>
                <ul className="max-h-64 overflow-auto text-xs text-slate-300">
                  {d.events.map((e) => (
                    <li key={e.seq} className="flex flex-wrap gap-x-3 border-b border-slate-800/50 py-1">
                      <span className="w-20 shrink-0 text-slate-500">{fmtTime(e.at)}</span>
                      <span className="w-40 shrink-0 font-medium">{e.type}</span>
                      <span className="min-w-0 break-all text-slate-500">{JSON.stringify(e.detail)}</span>
                    </li>
                  ))}
                </ul>
              </div>
            </Details>
          </>
        )}
      </main>
    </div>
  )
}
