export type Tone = 'ok' | 'bad' | 'warn' | 'info' | 'mute'

export function fmtTime(iso: string | number | null | undefined): string {
  if (iso == null) return '—'
  const d = typeof iso === 'number' ? new Date(iso * 1000) : new Date(iso)
  return Number.isNaN(d.getTime()) ? '—' : d.toLocaleTimeString()
}

export function fmtDateTime(iso: string | null | undefined): string {
  if (!iso) return '—'
  const d = new Date(iso)
  return Number.isNaN(d.getTime()) ? '—' : d.toLocaleString()
}

/** "12 s ago", "5 min ago", "3 h ago", "2 d ago". */
export function ago(iso: string | null | undefined, now = Date.now()): string {
  if (!iso) return '—'
  const s = Math.max(0, (now - new Date(iso).getTime()) / 1000)
  if (Number.isNaN(s)) return '—'
  if (s < 60) return `${Math.round(s)} s ago`
  if (s < 3600) return `${Math.round(s / 60)} min ago`
  if (s < 86400) return `${Math.round(s / 3600)} h ago`
  return `${Math.round(s / 86400)} d ago`
}

export function fmtSeconds(s: number | null | undefined): string {
  if (s == null || Number.isNaN(s)) return '—'
  if (s < 10) return `${s.toFixed(1)} s`
  if (s < 120) return `${Math.round(s)} s`
  return `${Math.floor(s / 60)} min ${Math.round(s % 60)} s`
}

/** "demo-order" -> "order": containers of the demo systems are named demo-<service>. */
const shortName = (target: string | null | undefined) => (target ?? '').replace(/^demo-/, '')

/** What the executor reported for a release rollback: "rolled 'demo-order' back from release 1.5.0 to 1.4.0 (...)". */
const rolledBackTo = (detail: string | null | undefined) => /back from release \S+ to (\S+)/.exec(detail ?? '')?.[1] ?? null

/**
 * A recovery action as a person would say it. Proposed (default): "Roll back order to its previous release"; done: "Rolled back order to 1.4.0"
 * (the version comes from the executor's own answer, never from a guess).
 */
export function actionText(a: { type: string; target: string | null } | null | undefined, opts: { done?: boolean; detail?: string | null } = {}): string {
  if (!a) return ''
  const t = shortName(a.target)
  const done = !!opts.done
  switch (a.type) {
    case 'no_action':
      return 'No automatic action'
    case 'restart':
      return `${done ? 'Restarted' : 'Restart'} ${t}`
    case 'rollback_config':
      return `${done ? 'Reset' : 'Reset'} the fault configuration of ${t}`
    case 'rollback_deployment': {
      const version = rolledBackTo(opts.detail)
      return done ? `Rolled back ${t}${version ? ` to ${version}` : ' to its previous release'}` : `Roll back ${t} to its previous release`
    }
    default:
      return `${a.type.replace(/_/g, ' ')}${t ? ` ${t}` : ''}`
  }
}

/** The same for the text form the lab report uses ("rollback_deployment demo-order"). */
export function actionTextFromString(s: string | null | undefined): string {
  if (!s) return ''
  const [type, ...rest] = s.trim().split(/\s+/)
  return actionText({ type, target: rest.join(' ') || null })
}
