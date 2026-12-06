import { useState } from 'react'
import { api, type ActionView, type OrchestrationSummary, type RunState, type RunView } from './api'
import { fmtDateTime, type Tone } from './format'
import { Badge, Card } from './ui'
import { usePoll } from './usePoll'

const POLL_MS = 3000

const RUN_STATE: Record<RunState, { label: string; tone: Tone; help: string }> = {
  running: { label: 'Running', tone: 'info', help: 'An agent is working on this incident right now.' },
  interrupted: { label: 'Interrupted', tone: 'warn', help: 'The backend stopped while this was running. It is taken over automatically after the restart.' },
  resuming: { label: 'Resuming', tone: 'info', help: 'Taken over after an interruption; continues from its last checkpoint.' },
  awaiting_approval: { label: 'Awaiting approval', tone: 'warn', help: 'Waiting for a person to approve a risky action. Nothing runs meanwhile.' },
  reconciliation_required: { label: 'Reconciliation required', tone: 'bad', help: 'A recovery action may or may not have been applied. Nothing is repeated until a person (or a read-only check) settles it.' },
  recovered: { label: 'Recovered', tone: 'ok', help: 'The incident was recovered and verified.' },
  failed: { label: 'Failed', tone: 'bad', help: 'The run ended without recovering the system.' },
  needs_attention: { label: 'Needs attention', tone: 'warn', help: 'No safe automatic action was left; a person should look.' },
  completed: { label: 'Completed', tone: 'mute', help: 'The analysis finished (no recovery was executed).' },
  unknown: { label: 'No run', tone: 'mute', help: 'No orchestration run is recorded (an incident from before durable runs existed).' },
}

export function RunBadge({ run }: { run: RunView | undefined | null }) {
  if (!run) return null
  const s = RUN_STATE[run.state] ?? RUN_STATE.unknown
  return (
    <Badge tone={s.tone} title={s.help}>
      {s.label}
      {run.resume_count > 0 ? ` · resumed ×${run.resume_count}` : ''}
    </Badge>
  )
}

const ACTION_TONE: Record<string, Tone> = { executed: 'ok', reconciled: 'warn', failed: 'bad', not_applied: 'mute', executing: 'info', unknown: 'bad' }

function Actions({ actions }: { actions: ActionView[] }) {
  if (actions.length === 0) return <p className="text-xs text-slate-500">No recovery action was started for this incident.</p>
  return (
    <ul className="space-y-1 text-xs">
      {actions.map((a) => (
        <li key={a.action_id} className="flex flex-wrap items-center gap-2 rounded border border-slate-800 bg-slate-950/50 px-2 py-1">
          <span className="font-mono text-slate-500">{a.action_id}</span>
          <span className="text-slate-200">
            {a.action_type} {a.target}
          </span>
          <span className="text-slate-500">round {a.round}</span>
          <Badge tone={ACTION_TONE[a.status] ?? 'mute'}>{a.status.replace('_', ' ')}</Badge>
          {a.detail && <span className="truncate text-slate-500">{a.detail}</span>}
        </li>
      ))}
    </ul>
  )
}

/** Where an incident's agent run is, what happened after a restart, and every recovery action with its id. */
export function RunCard({ incidentId }: { incidentId: string }) {
  const { data } = usePoll(() => api.incidentRun(incidentId), POLL_MS, `run-${incidentId}`)
  const [token, setToken] = useState('')
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState<string | null>(null)
  const run = data?.run
  if (!data) return null
  const state = run ? (RUN_STATE[run.state] ?? RUN_STATE.unknown) : RUN_STATE.unknown
  const resumed = (run?.history ?? []).filter((h) => h.status === 'resuming' || h.note)
  const reconcile = async (resolution: 'action_applied' | 'action_not_applied') => {
    if (!run) return
    setBusy(true)
    try {
      await api.reconcileRun(run.run_id, resolution, token || undefined)
      setMessage('Recorded. The run will be resumed.')
    } catch (e) {
      setMessage((e as Error).message)
    } finally {
      setBusy(false)
    }
  }
  return (
    <Card title="Agent run (crash-proof orchestration)" right={<RunBadge run={run} />}>
      <p className="mb-2 text-xs text-slate-400">{state.help}</p>
      {run ? (
        <div className="space-y-3 text-xs text-slate-300">
          <div className="flex flex-wrap gap-x-4 gap-y-1">
            <span>run <span className="font-mono">{run.run_id}</span></span>
            <span>stage <span className="font-mono text-sky-300">{run.stage ?? '—'}</span></span>
            <span>round {run.round}</span>
            <span>owner <span className="font-mono">{run.owner_id ?? '—'}</span></span>
            <span>started {fmtDateTime(run.started_at)}</span>
            {run.finished_at && <span>finished {fmtDateTime(run.finished_at)}</span>}
          </div>
          {run.note && <p className="rounded border border-slate-800 bg-slate-950/50 p-2 text-slate-300">{run.note}</p>}
          {resumed.length > 0 && (
            <div>
              <div className="mb-1 font-semibold uppercase tracking-wide text-slate-500">What happened</div>
              <ol className="space-y-0.5">
                {run.history.slice(-8).map((h, i) => (
                  <li key={i} className="flex gap-2">
                    <span className="text-slate-500">{fmtDateTime(h.at)}</span>
                    <span className="font-medium">{(RUN_STATE[h.status as RunState] ?? { label: h.status }).label}</span>
                    {h.stage && <span className="font-mono text-slate-400">{h.stage}</span>}
                    {h.note && <span className="text-slate-500">{h.note}</span>}
                  </li>
                ))}
              </ol>
            </div>
          )}
        </div>
      ) : (
        <p className="text-xs text-slate-500">No durable run is recorded for this incident.</p>
      )}
      <div className="mt-3">
        <div className="mb-1 text-xs font-semibold uppercase tracking-wide text-slate-500">Recovery actions (unique id each; a repeated id is never executed twice)</div>
        <Actions actions={data.actions} />
      </div>
      {run?.state === 'reconciliation_required' && (
        <div className="mt-3 space-y-2 rounded-lg border border-red-500/40 bg-red-500/10 p-3 text-xs text-red-100">
          <p>The outcome of a recovery action is unknown. Check the system, then say what happened. This does not execute anything.</p>
          <div className="flex flex-wrap items-center gap-2">
            <input value={token} onChange={(e) => setToken(e.target.value)} placeholder="Approver token (only if required)" className="rounded border border-slate-700 bg-slate-900 px-2 py-1" />
            <button disabled={busy} onClick={() => reconcile('action_applied')} className="rounded bg-emerald-600/80 px-2 py-1 font-medium text-white disabled:opacity-50">It was applied</button>
            <button disabled={busy} onClick={() => reconcile('action_not_applied')} className="rounded bg-amber-600/80 px-2 py-1 font-medium text-white disabled:opacity-50">It was not applied</button>
            {message && <span>{message}</span>}
          </div>
        </div>
      )}
    </Card>
  )
}

/** One line of counts for the whole backend: how many runs are in which state, locks and unresolved actions. */
export function OrchestrationStrip({ incidentIds }: { incidentIds: string[] }) {
  // only the runs, locks and actions of the incidents of the system on screen (the backend list spans every system)
  const { data: runs } = usePoll(api.orchestrationRuns, POLL_MS, 'orch-runs')
  const { data: all } = usePoll(api.orchestrationSummary, POLL_MS, 'orch-summary')
  const mine = new Set(incidentIds)
  const data: OrchestrationSummary | null =
    runs && all
      ? {
          counts: runs.filter((r) => mine.has(r.incident_id)).reduce<Record<string, number>>((c, r) => ({ ...c, [r.state]: (c[r.state] ?? 0) + 1 }), {}),
          locks: all.locks.filter((l) => mine.has(l.incident_id)),
          unresolved_actions: all.unresolved_actions.filter((a) => mine.has(a.incident_id)),
        }
      : null
  if (!data) return null
  const order: RunState[] = ['running', 'resuming', 'awaiting_approval', 'interrupted', 'reconciliation_required', 'recovered', 'needs_attention', 'failed']
  const active = order.filter((k) => (data.counts[k] ?? 0) > 0)
  if (active.length === 0 && data.locks.length === 0) return null
  return (
    <div className="flex flex-wrap items-center gap-2 rounded-lg border border-slate-800 bg-slate-900/60 px-3 py-2 text-xs text-slate-400">
      <span className="font-semibold uppercase tracking-wide text-slate-300">Agent runs</span>
      {active.map((k) => (
        <Badge key={k} tone={RUN_STATE[k].tone} title={RUN_STATE[k].help}>
          {data.counts[k]} {RUN_STATE[k].label.toLowerCase()}
        </Badge>
      ))}
      {data.locks.map((l) => (
        <Badge key={l.resource} tone="info" title={`Locked by ${l.incident_id} until ${l.expires_at}`}>
          lock: {l.resource}
        </Badge>
      ))}
      {data.unresolved_actions.length > 0 && <Badge tone="bad">{data.unresolved_actions.length} action(s) with unknown outcome</Badge>}
    </div>
  )
}
