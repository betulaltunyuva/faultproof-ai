import { Suspense, lazy, useEffect, useState } from 'react'
import AiStatus from './AiStatus'

// Each page (and its chart libraries) is a separate chunk, loaded when its tab is first opened.
const LiveSystem = lazy(() => import('./LiveSystem'))
const Experiments = lazy(() => import('./Experiments'))
const ChaosLab = lazy(() => import('./ChaosLab'))
const Memory = lazy(() => import('./Memory'))
const Security = lazy(() => import('./Security'))
const Reliability = lazy(() => import('./Reliability'))
const Predictive = lazy(() => import('./Predictive'))

const TABS = [
  { id: 'live', label: 'Live system' },
  { id: 'predictive', label: 'Predictive' },
  { id: 'lab', label: 'Chaos Lab' },
  { id: 'memory', label: 'Memory' },
  { id: 'security', label: 'Security Lab' },
  { id: 'reliability', label: 'Reliability' },
  { id: 'experiments', label: 'Experiments' },
] as const
type TabId = (typeof TABS)[number]['id']

function tabFromHash(): TabId {
  const hash = window.location.hash.replace('#', '')
  return TABS.some((t) => t.id === hash) ? (hash as TabId) : 'live'
}

export default function App() {
  const [tab, setTab] = useState<TabId>(tabFromHash)

  useEffect(() => {
    const on = () => setTab(tabFromHash())
    window.addEventListener('hashchange', on)
    return () => window.removeEventListener('hashchange', on)
  }, [])

  const open = (id: TabId) => {
    window.location.hash = id === 'live' ? '' : id
    setTab(id)
  }

  return (
    <div className="mx-auto max-w-7xl space-y-4 px-4 py-5 sm:px-6">
      <header className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-2xl font-bold tracking-tight text-white">
            FaultProof <span className="text-sky-400">AI</span>
          </h1>
          <p className="text-sm text-slate-400">Detect. Diagnose. Recover. Verify.</p>
        </div>
        <AiStatus />
        <nav className="flex gap-1 rounded-lg border border-slate-800 bg-slate-900/70 p-1" aria-label="Pages">
          {TABS.map((t) => (
            <button
              key={t.id}
              onClick={() => open(t.id)}
              aria-current={tab === t.id ? 'page' : undefined}
              className={`rounded-md px-3 py-1.5 text-sm font-medium transition ${
                tab === t.id ? 'bg-sky-500/20 text-sky-300' : 'text-slate-400 hover:text-slate-200'
              }`}
            >
              {t.label}
            </button>
          ))}
        </nav>
      </header>

      <Suspense fallback={<p className="text-sm text-slate-400">Loading…</p>}>
        {tab === 'live' ? <LiveSystem /> : tab === 'predictive' ? <Predictive /> : tab === 'lab' ? <ChaosLab /> : tab === 'memory' ? <Memory /> : tab === 'security' ? <Security /> : tab === 'reliability' ? <Reliability /> : <Experiments />}
      </Suspense>
    </div>
  )
}
