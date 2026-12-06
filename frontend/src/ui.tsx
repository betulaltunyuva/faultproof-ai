import { ChevronRight, Info } from 'lucide-react'
import { useState, type ComponentType, type ReactNode } from 'react'
import type { Tone } from './format'
import { TONE_TEXT } from './tones'

/** A short hint with the long explanation in a tooltip (hover, keyboard focus or tap). */
export function Tip({ text, align = 'center' }: { text: string; align?: 'center' | 'left' | 'right' }) {
  const pos = align === 'left' ? 'left-0' : align === 'right' ? 'right-0' : 'left-1/2 -translate-x-1/2'
  return (
    <span className="group relative inline-flex align-middle" tabIndex={0} aria-label={text}>
      <Info size={14} className="text-slate-500 transition group-hover:text-sky-300 group-focus:text-sky-300" aria-hidden />
      <span
        role="tooltip"
        className={`pointer-events-none absolute top-full z-30 mt-1.5 hidden w-64 max-w-[80vw] rounded-lg border border-slate-700 bg-slate-950 p-2.5 text-left text-xs font-normal normal-case leading-relaxed tracking-normal text-slate-300 shadow-xl group-hover:block group-focus:block ${pos}`}
      >
        {text}
      </span>
    </span>
  )
}

export function Card({
  title,
  right,
  children,
  className = '',
  help,
  icon: Icon,
}: {
  title?: ReactNode
  right?: ReactNode
  children: ReactNode
  className?: string
  help?: string
  icon?: ComponentType<{ size?: number; className?: string }>
}) {
  return (
    <section className={`rounded-xl border border-slate-800 bg-slate-900/70 shadow-lg shadow-black/20 ${className}`}>
      {(title || right) && (
        <header className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 px-4 py-3">
          <h2 className="flex items-center gap-2 text-sm font-semibold uppercase tracking-wide text-slate-300">
            {Icon && <Icon size={16} className="text-sky-400" />}
            {title}
            {help && <Tip text={help} align="left" />}
          </h2>
          {right}
        </header>
      )}
      <div className="p-4">{children}</div>
    </section>
  )
}

const TONES: Record<Tone, string> = {
  ok: 'bg-emerald-500/15 text-emerald-300 ring-emerald-500/30',
  bad: 'bg-red-500/15 text-red-300 ring-red-500/30',
  warn: 'bg-amber-500/15 text-amber-300 ring-amber-500/30',
  info: 'bg-sky-500/15 text-sky-300 ring-sky-500/30',
  mute: 'bg-slate-700/40 text-slate-300 ring-slate-600/40',
}

export function Badge({ tone = 'mute', children, title }: { tone?: Tone; children: ReactNode; title?: string }) {
  return (
    <span
      title={title}
      className={`inline-flex items-center rounded-full px-2 py-0.5 text-xs font-medium ring-1 ring-inset ${TONES[tone]}`}
    >
      {children}
    </span>
  )
}

/** Placeholder block shown while data loads (instead of a "Loading…" text). */
export function Skeleton({ className = 'h-4 w-full' }: { className?: string }) {
  return <div aria-hidden className={`animate-pulse rounded bg-slate-800/80 ${className}`} />
}

export function SkeletonCard({ lines = 3, className = '' }: { lines?: number; className?: string }) {
  return (
    <div role="status" aria-label="Loading" className={`space-y-2.5 rounded-xl border border-slate-800 bg-slate-900/70 p-4 ${className}`}>
      <Skeleton className="h-4 w-1/3" />
      {Array.from({ length: lines }, (_, i) => (
        <Skeleton key={i} className={`h-3 ${i === lines - 1 ? 'w-2/3' : 'w-full'}`} />
      ))}
    </div>
  )
}

/** A short, explanatory message for a section that has nothing to show yet. */
export function Empty({
  icon: Icon,
  title,
  children,
}: {
  icon?: ComponentType<{ size?: number; className?: string }>
  title: string
  children?: ReactNode
}) {
  return (
    <div className="flex flex-col items-center gap-1.5 rounded-lg border border-dashed border-slate-800 px-4 py-8 text-center">
      {Icon && <Icon size={26} className="text-slate-600" />}
      <p className="text-sm font-medium text-slate-300">{title}</p>
      {children && <p className="max-w-md text-xs text-slate-500">{children}</p>}
    </div>
  )
}

export function ErrorNote({ children }: { children: ReactNode }) {
  return <p className="rounded-lg border border-red-500/40 bg-red-500/10 px-3 py-2 text-sm text-red-200">{children}</p>
}

/** A big number with a label, a one-line explanation and an icon. */
export function Stat({
  label,
  value,
  sub,
  tone = 'mute',
  icon: Icon,
  help,
}: {
  label: string
  value: ReactNode
  sub?: ReactNode
  tone?: Tone
  icon: ComponentType<{ size?: number; className?: string }>
  help?: string
}) {
  return (
    <div className="rounded-xl border border-slate-800 bg-slate-900/70 p-4 shadow-lg shadow-black/20">
      <div className="flex items-center gap-2 text-xs font-medium uppercase tracking-wide text-slate-400">
        <Icon size={15} className={TONE_TEXT[tone]} />
        <span>{label}</span>
        {help && <Tip text={help} align="left" />}
      </div>
      <div className={`mt-2 text-3xl font-bold tracking-tight ${TONE_TEXT[tone]}`}>{value}</div>
      {sub && <div className="mt-1 text-xs leading-snug text-slate-500">{sub}</div>}
    </div>
  )
}

/** A collapsed section whose content is only built (and its data fetched) once it is opened. */
export function Details({ summary, children }: { summary: ReactNode; children: ReactNode }) {
  const [open, setOpen] = useState(false)
  return (
    <details className="group mt-3 rounded-lg border border-slate-800 bg-slate-950/40" onToggle={(e) => setOpen(e.currentTarget.open)}>
      <summary className="flex cursor-pointer select-none items-center gap-2 px-3 py-2 text-sm text-slate-400 hover:text-slate-200">
        <ChevronRight size={14} className="transition group-open:rotate-90" />
        {summary}
      </summary>
      {open && <div className="space-y-4 border-t border-slate-800 p-3">{children}</div>}
    </details>
  )
}
