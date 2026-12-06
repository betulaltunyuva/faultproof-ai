import { api } from './api'
import type { Tone } from './format'
import { Badge } from './ui'
import { usePoll } from './usePoll'

const STATES: Record<string, { label: string; tone: Tone }> = {
  available: { label: 'AI Available', tone: 'ok' },
  degraded: { label: 'Degraded Mode', tone: 'warn' },
  quota_exhausted: { label: 'Quota Exhausted', tone: 'bad' },
  unavailable: { label: 'Unavailable', tone: 'bad' },
  mock: { label: 'Mock LLM (not a live model)', tone: 'info' },
  not_configured: { label: 'Agents not running', tone: 'mute' },
}

/** The language model's health, derived from what really happened to recent calls. */
export default function AiStatus({ bare = false }: { bare?: boolean }) {
  const { data, error } = usePoll(api.llmStatus, 5000, 'llm-status')
  if (error || !data) return bare ? <Badge>unknown</Badge> : null
  const s = STATES[data.state] ?? { label: data.state, tone: 'mute' as Tone }
  const failures = Object.entries(data.failures ?? {})
    .map(([k, v]) => `${k} ×${v}`)
    .join(', ')
  const title = [
    data.message,
    data.requests != null ? `${data.requests} request(s), ${data.cache_hits ?? 0} served from cache` : '',
    failures && `failures: ${failures}`,
    data.last_error && `last error: ${data.last_error}`,
    data.state === 'degraded' || data.state === 'unavailable' || data.state === 'quota_exhausted'
      ? 'Agents fall back to rule-based, read-only analysis; no automatic recovery is planned without the model.'
      : '',
  ]
    .filter(Boolean)
    .join('\n')
  return (
    <div className="flex items-center gap-2 text-xs text-slate-400" title={title}>
      {!bare && <span>AI</span>}
      <Badge tone={s.tone} title={title}>
        {s.label}
      </Badge>
    </div>
  )
}
