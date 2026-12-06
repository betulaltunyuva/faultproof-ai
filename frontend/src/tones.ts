import type { Tone } from './format'

export const TONE_TEXT: Record<Tone, string> = {
  ok: 'text-emerald-300',
  bad: 'text-red-300',
  warn: 'text-amber-300',
  info: 'text-sky-300',
  mute: 'text-slate-300',
}

export const TONE_PANEL: Record<Tone, string> = {
  ok: 'border-emerald-500/40 bg-emerald-500/10',
  bad: 'border-red-500/60 bg-red-500/10',
  warn: 'border-amber-500/50 bg-amber-500/10',
  info: 'border-sky-500/40 bg-sky-500/10',
  mute: 'border-slate-700 bg-slate-800/50',
}
