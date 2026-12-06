import type { CrossVerdict, Incident } from './api'
import { api } from './api'
import type { Tone } from './format'
import { Badge, Card } from './ui'
import { usePoll } from './usePoll'

const STATUS: Record<CrossVerdict['status'], { label: string; tone: Tone }> = {
  accepted: { label: 'used as a hint', tone: 'ok' },
  warning: { label: 'warning only', tone: 'warn' },
  rejected: { label: 'not used', tone: 'mute' },
}
const HELPED: Record<string, string> = {
  helped: 'the hint pointed the right way (verified recovery)',
  did_not_help: 'the hint did not help (verification failed): kept on record',
  pointed_the_right_way: 'the hint warned against it and the action did fail',
  uncertain: 'uncertain: the real outcome does not settle it',
  not_counted: 'the experience was shown but did not count',
}

function Verdict({ v }: { v: CrossVerdict }) {
  const s = STATUS[v.status]
  return (
    <li className="space-y-1 rounded border border-slate-800 bg-slate-950/50 px-2 py-1.5 text-xs">
      <div className="flex flex-wrap items-center gap-2">
        <span className="font-mono text-slate-500">{v.source_incident}</span>
        <span className="text-slate-300">from {v.source_system}</span>
        <Badge tone={s.tone}>{s.label}</Badge>
        <Badge tone={v.source_result === 'success' ? 'ok' : 'bad'}>{v.source_result === 'success' ? 'verified success there' : 'verified failure there'}</Badge>
        {v.similarity !== null && (
          <span className="text-slate-400" title="A structural similarity, not a probability that the action works here.">
            similarity {v.similarity.toFixed(2)}
          </span>
        )}
      </div>
      {v.similar.length > 0 && <div className="text-slate-400">alike: {v.similar.join(', ')}</div>}
      {v.different.length > 0 && <div className="text-amber-300/90">different: {v.different.join(', ')}</div>}
      {v.flags.map((f) => (
        <div key={f} className="text-amber-300">
          Negative-transfer warning: {f}
        </div>
      ))}
      <div className="text-slate-500">{v.reasons.join(' · ')}</div>
    </li>
  )
}

/** What experience of OTHER systems was considered for this incident's decisions, why it was used or refused, and what really happened. */
export default function CrossSystem({ incident }: { incident: Incident }) {
  const { data, error } = usePoll(() => api.incidentCrossSystem(incident.incident_id), 4000, `cross-${incident.incident_id}`)
  if (error) return <Card title="Cross-system intelligence"><p className="text-xs text-red-300">Could not load: {error}</p></Card>
  if (!data) return null
  const p = data.policy
  return (
    <Card
      title="Cross-system intelligence"
      right={
        <Badge tone={p?.enabled && p.learn_from_others ? 'info' : 'mute'}>
          {p?.enabled && p.learn_from_others ? `learns from other systems (${p.organization})` : 'off for this system'}
        </Badge>
      }
    >
      <p className="mb-2 text-xs text-slate-500">{data.rule}</p>
      {data.feedback.length === 0 ? (
        <p className="text-sm text-slate-300">{data.message ?? 'No transferable evidence'}</p>
      ) : (
        <div className="space-y-3">
          {data.feedback.map((f) => (
            <div key={f.feedback_id} className="space-y-2 rounded-md border border-slate-800 p-2">
              <div className="flex flex-wrap items-center gap-2 text-xs">
                <span className="font-medium text-slate-200">
                  {f.plan_id} · {f.label}
                </span>
                <span className="text-slate-500">round {f.round}</span>
                {f.selected && <Badge tone="info">chosen</Badge>}
                <Badge tone={f.used ? 'ok' : 'mute'}>{f.used ? `${f.used} experience(s) counted, net ${f.net >= 0 ? '+' : ''}${f.net.toFixed(2)}` : 'nothing counted'}</Badge>
                {f.changed_selection && <Badge tone="warn">changed which plan was chosen</Badge>}
                {f.effect_points !== 0 && <span className="text-slate-400">{f.effect_points > 0 ? '+' : ''}{f.effect_points} points</span>}
              </div>
              <ul className="space-y-1">
                {f.verdicts.map((v) => (
                  <Verdict key={v.record_id} v={v} />
                ))}
              </ul>
              {f.hints.length > 0 && (
                <p className="text-xs text-slate-500">Hypothesis hint only: {f.hints[0].note}</p>
              )}
              <div className="text-xs text-slate-400">
                <span className="text-slate-500">This system's own checks: </span>
                Safety {f.safety?.decision ?? 'not reached'} · approval {f.approval?.decision ?? 'not needed / not reached'} ·{' '}
                {f.real_result ? <>real result: <strong className="text-slate-200">{f.real_result.replace('_', ' ')}</strong>{f.real_impact ? ` (${f.real_impact})` : ''}</> : 'real result: pending'}
                {f.helped && <div className="mt-0.5 text-slate-500">{HELPED[f.helped] ?? f.helped}</div>}
              </div>
            </div>
          ))}
        </div>
      )}
    </Card>
  )
}
