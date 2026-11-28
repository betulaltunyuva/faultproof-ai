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
