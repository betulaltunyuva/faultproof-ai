import { Activity, ChevronDown, FlaskConical, LayoutDashboard, Radio, Wrench } from 'lucide-react'
import { Suspense, lazy, useEffect, useRef, useState } from 'react'
import AiStatus from './AiStatus'
import { buildHash, useRoute } from './route'
import { SkeletonCard } from './ui'
import { useLive } from './useLive'

// Each page (and its chart libraries) is a separate chunk, loaded when its tab is first opened.
const Overview = lazy(() => import('./Overview'))
const LiveSystem = lazy(() => import('./LiveSystem'))
const Experiments = lazy(() => import('./Experiments'))
const ChaosLab = lazy(() => import('./ChaosLab'))
const Memory = lazy(() => import('./Memory'))
const Security = lazy(() => import('./Security'))
const Reliability = lazy(() => import('./Reliability'))
const Predictive = lazy(() => import('./Predictive'))

const MAIN = [
  { id: 'overview', label: 'Overview', icon: LayoutDashboard },
  { id: 'live', label: 'Live system', icon: Activity },
  { id: 'lab', label: 'Chaos Lab', icon: Wrench },
  { id: 'experiments', label: 'Experiments', icon: FlaskConical },
] as const
const ADVANCED = [
  { id: 'predictive', label: 'Predictive' },
  { id: 'memory', label: 'Memory' },
  { id: 'security', label: 'Security Lab' },
  { id: 'reliability', label: 'Reliability' },
] as const
type TabId = (typeof MAIN)[number]['id'] | (typeof ADVANCED)[number]['id']
const ALL: string[] = [...MAIN.map((t) => t.id), ...ADVANCED.map((t) => t.id)]

const PAGES: Record<TabId, React.LazyExoticComponent<() => React.JSX.Element>> = {
  overview: Overview,
  live: LiveSystem,
  lab: ChaosLab,
  experiments: Experiments,
  predictive: Predictive,
  memory: Memory,
  security: Security,
  reliability: Reliability,
}

const linkClass = (active: boolean) =>
  `inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 text-sm font-medium transition ${active ? 'bg-sky-500/20 text-sky-300' : 'text-slate-400 hover:text-slate-200'}`

/** Dropdown for the less-used pages. Closes on outside click and Escape. */
function AdvancedMenu({ tab }: { tab: string }) {
  const [open, setOpen] = useState(false)
  const box = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (!open) return
    const outside = (e: MouseEvent) => !box.current?.contains(e.target as Node) && setOpen(false)
    const esc = (e: KeyboardEvent) => e.key === 'Escape' && setOpen(false)
    document.addEventListener('mousedown', outside)
    document.addEventListener('keydown', esc)
    return () => {
      document.removeEventListener('mousedown', outside)
      document.removeEventListener('keydown', esc)
    }
  }, [open])
  const active = ADVANCED.some((t) => t.id === tab)
  return (
    <div ref={box} className="relative">
      <button onClick={() => setOpen(!open)} aria-expanded={open} aria-haspopup="menu" className={linkClass(active)}>
        {active ? ADVANCED.find((t) => t.id === tab)?.label : 'Advanced'}
        <ChevronDown size={14} className={`transition ${open ? 'rotate-180' : ''}`} aria-hidden />
      </button>
      {open && (
        <div role="menu" className="absolute right-0 z-40 mt-1 w-44 rounded-lg border border-slate-700 bg-slate-950 p-1 shadow-xl">
          {ADVANCED.map((t) => (
            <a key={t.id} role="menuitem" href={buildHash(t.id)} onClick={() => setOpen(false)} className={`block rounded-md px-3 py-2 text-sm ${tab === t.id ? 'bg-sky-500/20 text-sky-300' : 'text-slate-300 hover:bg-slate-800'}`}>
              {t.label}
            </a>
          ))}
        </div>
      )}
    </div>
  )
}

/** Whether pages get pushed changes (live) or refresh on a timer (polling). */
function LiveIndicator() {
  const { connected } = useLive()
  return (
    <span
      className={`inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 text-xs ${connected ? 'bg-emerald-500/10 text-emerald-300' : 'bg-slate-800 text-slate-400'}`}
      title={connected ? 'Connected: changes appear as soon as an agent records them.' : 'Not connected to the live stream: the pages refresh every few seconds instead.'}
    >
      <Radio size={12} className={connected ? 'animate-pulse' : ''} aria-hidden />
      {connected ? 'Live' : 'Polling'}
    </span>
  )
}

export default function App() {
  const route = useRoute()
  const tab = (ALL.includes(route.tab) ? route.tab : 'overview') as TabId
  const Page = PAGES[tab]

  return (
    <div className="mx-auto max-w-7xl space-y-5 px-3 py-4 sm:px-6 sm:py-5">
      <header className="flex flex-wrap items-center justify-between gap-x-4 gap-y-3">
        <div className="flex items-center gap-3">
          <div>
            <h1 className="text-xl font-bold tracking-tight text-white sm:text-2xl">
              FaultProof <span className="text-sky-400">AI</span>
            </h1>
            <p className="text-xs text-slate-400 sm:text-sm">Detect. Diagnose. Recover. Verify.</p>
          </div>
          <LiveIndicator />
          {tab !== 'overview' && <AiStatus />}
        </div>
        <nav className="flex flex-wrap gap-1 rounded-lg border border-slate-800 bg-slate-900/70 p-1" aria-label="Pages">
          {MAIN.map((t) => {
            const Icon = t.icon
            return (
              <a key={t.id} href={buildHash(t.id)} aria-current={tab === t.id ? 'page' : undefined} className={linkClass(tab === t.id)}>
                <Icon size={15} aria-hidden /> {t.label}
              </a>
            )
          })}
          <AdvancedMenu tab={tab} />
        </nav>
      </header>

      <Suspense
        fallback={
          <div className="space-y-4">
            <SkeletonCard lines={2} />
            <SkeletonCard lines={5} />
          </div>
        }
      >
        <Page />
      </Suspense>
    </div>
  )
}
