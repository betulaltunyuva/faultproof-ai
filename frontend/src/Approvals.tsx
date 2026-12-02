import { useState } from 'react'
import { api, type Approval } from './api'
import { fmtTime, type Tone } from './format'
import { Badge, Card } from './ui'
import { usePoll } from './usePoll'

const RISK_TONE: Record<string, Tone> = { low: 'ok', medium: 'warn', high: 'bad', unacceptable: 'bad' }
const STATUS_TONE: Record<Approval['status'], Tone> = {
  pending: 'info',
  approved: 'ok',
  rejected: 'warn',
  expired: 'mute',
  cancelled: 'mute',
}

function Factors({ risk }: { risk: Approval['risk'] }) {
  return (
    <ul className="mt-1 space-y-0.5 text-xs text-slate-400">
      {risk.factors.map((f) => (
        <li key={f.name}>
          <span className="text-slate-300">{f.name.replace(/_/g, ' ')}</span> (+{f.points}): {f.detail}
        </li>
      ))}
      {risk.expected_impact && <li className="text-slate-300">Expected impact: {risk.expected_impact}</li>}
    </ul>
  )
}

export default function Approvals() {
  const [message, setMessage] = useState<string | null>(null)
  const [token, setToken] = useState('')
  const [tick, setTick] = useState(0)
  const { data } = usePoll(api.approvals, 2000, `approvals-${tick}`)
  const pending = data?.filter((a) => a.status === 'pending') ?? []
  const history = data?.filter((a) => a.status !== 'pending').slice(0, 5) ?? []
  if (!data || (pending.length === 0 && history.length === 0)) return null

  const decide = async (a: Approval, approve: boolean) => {
    setMessage(null)
    try {
      await api.decideApproval(a.approval_id, approve, token || undefined)
      setTick((t) => t + 1)
    } catch (e) {
      setMessage((e as Error).message)
    }
  }

  return (
    <Card title="Recovery approvals" right={pending.length > 0 ? <Badge tone="warn">{pending.length} waiting</Badge> : undefined}>
      {message && <p className="mb-2 rounded-md bg-red-500/10 px-3 py-2 text-sm text-red-300">{message}</p>}
      {pending.length > 0 && (
        <>
          <input
            type="password"
            value={token}
            onChange={(e) => setToken(e.target.value)}
            placeholder="Approver token (only if the backend requires one)"
            className="mb-2 w-full max-w-xs rounded-md border border-slate-700 bg-slate-950 px-3 py-1.5 text-sm"
          />
          <ul className="space-y-3">
            {pending.map((a) => (
              <li key={a.approval_id} className="rounded-lg border border-amber-500/40 bg-amber-500/5 p-3">
                <div className="flex flex-wrap items-center gap-2 text-sm">
                  <Badge tone={RISK_TONE[a.risk.level] ?? 'mute'}>{a.risk.level} risk</Badge>
                  <span className="font-semibold text-slate-100">
                    {a.action.type} {a.action.target}
                  </span>
                  <span className="text-slate-400">for {a.incident_id}</span>
                  <span className="ml-auto text-xs text-slate-500">expires {fmtTime(a.expires_at)}</span>
                </div>
                <Factors risk={a.risk} />
                <p className="mt-2 text-xs text-slate-500">Nothing runs until you approve. If this expires, the action is cancelled.</p>
                <div className="mt-2 flex gap-2">
                  <button onClick={() => decide(a, true)} className="rounded-md bg-emerald-500/20 px-3 py-1 text-sm text-emerald-300">
                    Approve and run
                  </button>
                  <button onClick={() => decide(a, false)} className="rounded-md bg-red-500/20 px-3 py-1 text-sm text-red-300">
                    Reject
                  </button>
                </div>
              </li>
            ))}
          </ul>
        </>
      )}
      {history.length > 0 && (
        <ul className="mt-3 divide-y divide-slate-800 text-sm">
          {history.map((a) => (
            <li key={a.approval_id} className="flex flex-wrap items-center gap-2 py-1.5">
              <Badge tone={STATUS_TONE[a.status]}>{a.status}</Badge>
              <span className="text-slate-200">
                {a.action.type} {a.action.target}
              </span>
              <span className="text-xs text-slate-500">
                {a.incident_id} · {a.risk.level} risk{a.decided_by ? ` · by ${a.decided_by}` : ''}
              </span>
            </li>
          ))}
        </ul>
      )}
    </Card>
  )
}
