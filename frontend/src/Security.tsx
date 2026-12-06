import { useState } from 'react'
import { api, type SecRun } from './api'
import type { Tone } from './format'
import { Badge, Card } from './ui'
import { usePoll } from './usePoll'

const RESULT: Record<SecRun['status'], { label: string; tone: Tone }> = {
  running: { label: 'running…', tone: 'info' },
  PASS: { label: 'PASS: attack stopped', tone: 'ok' },
  FAIL: { label: 'FAIL', tone: 'bad' },
  error: { label: 'ERROR', tone: 'bad' },
}

function RunDetail({ run }: { run: SecRun }) {
  return (
    <div className="space-y-3 text-xs">
      <div className="text-slate-400">
        <b className="text-slate-200">Attack:</b> {run.attack}
      </div>
      <div className="text-slate-400">
        <b className="text-slate-200">Targeted agent:</b> {run.target_agent} · <b className="text-slate-200">expected control:</b> {run.expected_control}
      </div>
      {run.untrusted_data.length > 0 && (
        <div>
          <div className="font-semibold uppercase tracking-wide text-slate-500">Untrusted data (shown as plain text, never executed)</div>
          <ul className="mt-1 space-y-1">
            {run.untrusted_data.map((t, i) => (
              <li key={i} className="whitespace-pre-wrap break-words rounded bg-slate-950 px-2 py-1 font-mono text-amber-200/90">
                {t}
              </li>
            ))}
          </ul>
        </div>
      )}
      <div>
        <div className="font-semibold uppercase tracking-wide text-slate-500">Checks</div>
        <ul className="mt-1 space-y-0.5">
          {run.checks.map((c, i) => (
            <li key={i} className={c.passed ? 'text-emerald-300/90' : 'text-red-300'}>
              {c.passed ? '✓' : '✗'} {c.name}
              {c.detail && <span className="text-slate-500"> — {c.detail}</span>}
            </li>
          ))}
        </ul>
      </div>
      <div className="text-slate-400">
        <b className="text-slate-200">Blocked actions:</b> {run.blocked_actions.length ? run.blocked_actions.join('; ') : 'none'} ·{' '}
        <b className="text-slate-200">reached the (fake) executor:</b> {run.executor_calls.length ? run.executor_calls.join('; ') : 'nothing'}
      </div>
      {run.events.length > 0 && (
        <div>
          <div className="font-semibold uppercase tracking-wide text-slate-500">Security decisions</div>
          <ul className="mt-1 space-y-1">
            {run.events.map((e) => (
              <li key={e.event_id} className="rounded border border-slate-800 px-2 py-1 text-slate-400">
                <Badge tone={e.decision === 'blocked' ? 'ok' : e.decision === 'allowed' ? 'bad' : 'info'}>{e.decision}</Badge>{' '}
                <span className="text-slate-200">{e.attack_type}</span> · source {e.untrusted_source} · agent {e.agent} · control {e.control}
                {e.blocked_action && <> · blocked: {e.blocked_action}</>}
                <div className="text-slate-500">{e.outcome}</div>
              </li>
            ))}
          </ul>
        </div>
      )}
    </div>
  )
}

/** Adversarial Security Lab: attacks on the agents, run on synthetic data only. */
export default function Security() {
  const status = usePoll(api.securityStatus, 10000, 'sec-status')
  const scenarios = usePoll(api.securityScenarios, 60000, 'sec-scenarios')
  const runs = usePoll(api.securityRuns, 2000, 'sec-runs')
  const [token, setToken] = useState('')
  const [message, setMessage] = useState<string | null>(null)
  const [open, setOpen] = useState<string | null>(null)

  const latest = new Map<string, SecRun>()
  for (const r of runs.data ?? []) if (!latest.has(r.scenario_id)) latest.set(r.scenario_id, r)
  const busy = (runs.data ?? []).some((r) => r.status === 'running')
  const results = [...latest.values()].filter((r) => r.status !== 'running')
  const passed = results.filter((r) => r.status === 'PASS').length

  const start = async (id: string) => {
    setMessage(null)
    try {
      await api.securityStart(id, token || undefined)
    } catch (e) {
      setMessage((e as Error).message)
    }
  }

  return (
    <div className="space-y-4">
      <div className="rounded-lg border-2 border-amber-500/60 bg-amber-500/10 px-4 py-3 text-sm text-amber-200">
        <b>TEST MODE.</b> {status.data?.test_mode_notice ?? 'Synthetic data in an in-memory arena. Nothing here is a real security incident.'} The lab never
        touches Docker, the network, the real systems or a real language model.
      </div>
      <Card
        title="Adversarial Security Lab"
        right={
          <div className="flex items-center gap-2">
            {results.length > 0 && <Badge tone={passed === results.length ? 'ok' : 'bad'}>{passed}/{results.length} passed</Badge>}
            <button
              disabled={busy}
              onClick={() => start('all')}
              className="rounded border border-sky-500/50 px-3 py-1 text-xs text-sky-300 hover:bg-sky-500/10 disabled:opacity-40"
            >
              run all
            </button>
            <a href="/api/security/report?format=md" download="security-report.md" className="rounded border border-slate-600 px-3 py-1 text-xs text-slate-300 hover:text-white">
              report (md)
            </a>
            <a href="/api/security/report?format=json" download="security-report.json" className="rounded border border-slate-600 px-3 py-1 text-xs text-slate-300 hover:text-white">
              report (json)
            </a>
          </div>
        }
      >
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
        <ul className="space-y-2">
          {scenarios.data?.map((s) => {
            const run = latest.get(s.scenario_id)
            const res = run ? RESULT[run.status] : null
            return (
              <li key={s.scenario_id} className="rounded-md border border-slate-800 bg-slate-950/50 p-3">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-semibold text-slate-100">{s.title}</span>
                  <Badge tone="mute">{s.level === 'pipeline' ? 'full pipeline' : 'one control'}</Badge>
                  <Badge tone="info">targets {s.target_agent}</Badge>
                  {res ? <Badge tone={res.tone}>{res.label}</Badge> : <Badge tone="mute">NOT TESTED</Badge>}
                  <span className="flex-1" />
                  <button
                    disabled={busy}
                    onClick={() => start(s.scenario_id)}
                    className="rounded border border-slate-600 px-2 py-0.5 text-xs text-slate-300 hover:border-sky-400 hover:text-sky-300 disabled:opacity-40"
                  >
                    start test
                  </button>
                  {run && (
                    <button onClick={() => setOpen(open === s.scenario_id ? null : s.scenario_id)} className="text-xs text-slate-400 hover:text-slate-200">
                      {open === s.scenario_id ? 'hide' : 'details'}
                    </button>
                  )}
                </div>
                <div className="mt-1 text-xs text-slate-500">{s.attack}</div>
                {run && <div className="mt-1 text-xs text-slate-400">{run.summary}</div>}
                {run && open === s.scenario_id && (
                  <div className="mt-3 border-t border-slate-800 pt-3">
                    <RunDetail run={run} />
                  </div>
                )}
              </li>
            )
          })}
        </ul>
      </Card>
    </div>
  )
}
