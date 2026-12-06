import { useState } from 'react'
import { api, type LabExperimentDetail, type StageState } from './api'
import { fmtTime, type Tone } from './format'
import { Badge, Card } from './ui'
import { usePoll } from './usePoll'

const OUTCOME: Record<string, { label: string; tone: Tone }> = {
  recovered: { label: 'Recovered and verified', tone: 'ok' },
  recovery_failed: { label: 'Recovery failed', tone: 'bad' },
  blocked_by_safety: { label: 'Blocked by Safety', tone: 'warn' },
  analysis_failed: { label: 'Analysis failed', tone: 'bad' },
  not_detected: { label: 'Not detected', tone: 'bad' },
  timed_out: { label: 'Agents timed out', tone: 'bad' },
  stopped: { label: 'Stopped by operator', tone: 'mute' },
  partially_recovered: { label: 'Partially recovered', tone: 'warn' },
  needs_attention: { label: 'Needs attention', tone: 'warn' },
  inconclusive: { label: 'Inconclusive', tone: 'mute' },
  unknown: { label: 'No recovery executed', tone: 'mute' },
}
const STAGE_TONE: Record<StageState['state'], Tone> = {
  pending: 'mute',
  running: 'info',
  ok: 'ok',
  failed: 'bad',
  rejected: 'warn',
  skipped: 'mute',
}

function Stages({ stages }: { stages: StageState[] }) {
  return (
    <ol className="grid grid-cols-2 gap-2 sm:grid-cols-3 lg:grid-cols-6">
      {stages.map((s) => (
        <li key={s.stage} className="rounded-lg border border-slate-800 bg-slate-950/50 p-2">
          <div className="text-xs capitalize text-slate-400">{s.stage}</div>
          <Badge tone={STAGE_TONE[s.state]}>{s.state === 'running' ? 'in progress' : s.state}</Badge>
          {s.detail && <div className="mt-1 break-words text-xs text-slate-500">{s.detail}</div>}
        </li>
      ))}
    </ol>
  )
}

function Report({ d }: { d: LabExperimentDetail }) {
  const r = d.report
  if (!r) return <p className="text-sm text-slate-400">The report is written when the experiment ends.</p>
  const o = OUTCOME[r.outcome] ?? { label: r.outcome, tone: 'mute' as Tone }
  const rows: [string, string][] = [
    ['Detected', r.detected ? `yes${r.mttd_s != null ? `, after ${r.mttd_s} s` : ''}` : 'no'],
    ['Ground-truth root cause', r.root_causes.join(', ')],
    ['Diagnosis candidates', r.rca_candidates.join(', ') || '—'],
    ['Ground truth named', r.rca_hits.length ? r.rca_hits.join(', ') : 'none'],
    ['Proposed action', r.proposed_action ?? '—'],
    ['Safety / recovery / verification', `${r.safety_decision ?? '—'} / ${r.recovery_status ?? '—'} / ${r.verification_status ?? '—'}`],
    ['System healthy at the end', r.system_healthy_at_end == null ? '—' : r.system_healthy_at_end ? 'yes' : 'NO'],
    ['Cleanup', r.cleanup_ok == null ? '—' : r.cleanup_ok ? 'completed' : 'INCOMPLETE'],
    ['Duration', r.duration_s != null ? `${r.duration_s} s` : '—'],
    ['Recovered by the agents', r.agents_recovered == null ? 'not measured' : r.agents_recovered ? 'yes: no injected fault was left for the cleanup' : 'NO'],
  ]
  return (
    <div className="space-y-3">
      <Badge tone={o.tone}>{o.label}</Badge>
      <dl className="grid gap-x-6 gap-y-1 text-sm sm:grid-cols-2">
        {rows.map(([k, v]) => (
          <div key={k} className="flex justify-between gap-3 border-b border-slate-800/60 py-1">
            <dt className="text-slate-400">{k}</dt>
            <dd className="text-right text-slate-200">{v}</dd>
          </div>
        ))}
      </dl>
      {r.faults.length > 0 && (
        <ul className="space-y-1 text-xs">
          {r.faults.map((f) => (
            <li key={f.fault_id} className="flex flex-wrap gap-2 text-slate-300">
              <span className="font-mono text-slate-500">{f.fault_id}</span>
              <b>{f.root_cause}</b>
              <Badge tone={f.status === 'recovered' ? 'ok' : f.status === 'failed' ? 'bad' : 'warn'}>{f.status}</Badge>
              <span className="text-slate-500">{f.action ?? 'no automatic action'} · verification {f.verification_status}</span>
            </li>
          ))}
        </ul>
      )}
      {r.cleanup_repaired.length > 0 && (
        <p className="rounded-md bg-amber-500/10 px-3 py-2 text-xs text-amber-200">
          Repaired by the lab&apos;s cleanup, NOT by the agents: {r.cleanup_repaired.join('; ')}
        </p>
      )}
      {r.notes.map((n) => (
        <p key={n} className="text-xs text-slate-400">
          {n}
        </p>
      ))}
    </div>
  )
}

export default function ChaosLab() {
  const [token, setToken] = useState('')
  const [selected, setSelected] = useState<string | null>(null)
  const [message, setMessage] = useState<string | null>(null)
  const status = usePoll(api.labStatus, 4000, 'status')
  const scenarios = usePoll(api.labScenarios, 30000, 'scenarios')
  const list = usePoll(api.labExperiments, 4000, 'list')
  const activeId = status.data?.active_experiment ?? null
  const shown = selected ?? activeId ?? list.data?.[0]?.experiment_id ?? null
  const detail = usePoll(shown ? () => api.labExperiment(shown) : null, 2000, `exp:${shown}`)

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
  const d = detail.data
  return (
    <div className="space-y-4">
      <Card
        title="Chaos Lab: start a real fault and watch the agents"
        right={<Badge tone={enabled ? 'ok' : 'warn'}>{enabled ? 'enabled' : 'disabled'}</Badge>}
      >
        <p className="mb-3 text-sm text-slate-400">
          Faults run only on the local demo system and only from this allow-list. One experiment at a time; the fault is
          always removed at the end.
          {status.data && !enabled && ' Starting is disabled: run the backend with FAULTPROOF_CHAOS_LAB=1.'}
        </p>
        {status.data?.token_required && (
          <input
            type="password"
            value={token}
            onChange={(e) => setToken(e.target.value)}
            placeholder="Lab token (X-Lab-Token)"
            className="mb-3 w-full max-w-xs rounded-md border border-slate-700 bg-slate-950 px-3 py-1.5 text-sm"
          />
        )}
        {message && <p className="mb-3 rounded-md bg-red-500/10 px-3 py-2 text-sm text-red-300">{message}</p>}
        {scenarios.error && <p className="text-sm text-red-300">{scenarios.error}</p>}
        <ul className="grid gap-2 md:grid-cols-2">
          {scenarios.data?.map((s) => (
            <li key={s.id} className="rounded-lg border border-slate-800 bg-slate-950/40 p-3">
              <div className="flex items-start justify-between gap-2">
                <div>
                  <div className="text-sm font-medium text-slate-100">{s.title}</div>
                  <div className="text-xs text-slate-500">
                    {s.category.replace('_', ' ')} · {s.faults.length} fault{s.faults.length > 1 ? 's' : ''} · root cause:{' '}
                    {s.root_causes.join(' + ')}
                  </div>
                </div>
                <button
                  disabled={!enabled || !s.available || activeId !== null}
                  onClick={() => start(s.id)}
                  className="shrink-0 rounded-md bg-sky-500/20 px-3 py-1 text-sm font-medium text-sky-300 disabled:cursor-not-allowed disabled:opacity-40"
                >
                  Start
                </button>
              </div>
              {!s.available && <p className="mt-1 text-xs text-amber-300">{s.unavailable_reason}</p>}
            </li>
          ))}
        </ul>
      </Card>

      {d && (
        <Card
          title={`${d.experiment_id} · ${d.scenario_title}`}
          right={
            d.status === 'running' ? (
              <button onClick={() => stop(d.experiment_id)} className="rounded-md bg-red-500/20 px-3 py-1 text-sm text-red-300">
                Stop and clean up
              </button>
            ) : (
              <div className="flex gap-3 text-sm">
                <a className="text-sky-400 hover:underline" href={`/api/chaos/experiments/${d.experiment_id}/export?format=json`}>
                  JSON
                </a>
                <a className="text-sky-400 hover:underline" href={`/api/chaos/experiments/${d.experiment_id}/export?format=csv`}>
                  CSV
                </a>
              </div>
            )
          }
        >
          <div className="space-y-4">
            <div className="flex flex-wrap items-center gap-2 text-sm text-slate-400">
              <Badge tone={d.status === 'running' ? 'info' : 'mute'}>{d.status}</Badge>
              started {fmtTime(d.started_at)}
              {d.finished_at && <> · finished {fmtTime(d.finished_at)}</>}
              {d.incident_id && <> · incident {d.incident_id}</>}
            </div>
            <Stages stages={d.stages} />
            <Report d={d} />
            <details>
              <summary className="cursor-pointer text-sm text-slate-400">Event history ({d.events.length})</summary>
              <ul className="mt-2 max-h-64 overflow-auto text-xs text-slate-300">
                {d.events.map((e) => (
                  <li key={e.seq} className="flex gap-3 border-b border-slate-800/50 py-1">
                    <span className="w-20 shrink-0 text-slate-500">{fmtTime(e.at)}</span>
                    <span className="w-40 shrink-0 font-medium">{e.type}</span>
                    <span className="break-all text-slate-500">{JSON.stringify(e.detail)}</span>
                  </li>
                ))}
              </ul>
            </details>
          </div>
        </Card>
      )}

      {list.data && list.data.length > 0 && (
        <Card title="Past experiments">
          <ul className="divide-y divide-slate-800 text-sm">
            {list.data.map((e) => (
              <li key={e.experiment_id}>
                <button
                  onClick={() => setSelected(e.experiment_id)}
                  className="flex w-full items-center justify-between gap-3 py-2 text-left hover:bg-slate-800/40"
                >
                  <span>
                    <span className="text-slate-200">{e.scenario_title}</span>
                    <span className="ml-2 text-xs text-slate-500">{e.experiment_id}</span>
                  </span>
                  <Badge tone={OUTCOME[e.report?.outcome ?? '']?.tone ?? 'info'}>
                    {e.report ? (OUTCOME[e.report.outcome]?.label ?? e.report.outcome) : e.status}
                  </Badge>
                </button>
              </li>
            ))}
          </ul>
        </Card>
      )}
    </div>
  )
}
