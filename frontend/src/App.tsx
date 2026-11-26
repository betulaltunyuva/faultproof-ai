import { useEffect, useState } from 'react'
import { api, type HealthState, type SystemConfig, type SystemStatus } from './api'

const POLL_MS = 3000

const STATE_LABEL: Record<HealthState, string> = {
  healthy: 'Healthy',
  unhealthy: 'Unhealthy',
  unreachable: 'Unreachable',
  unknown: 'Observed via dependants',
}

export default function App() {
  const [systems, setSystems] = useState<SystemConfig[]>([])
  const [status, setStatus] = useState<SystemStatus | null>(null)
  const [error, setError] = useState<string | null>(null)
  const system = systems[0]

  // One polling loop: keeps retrying until the backend answers, so the page recovers
  // on its own when the backend is started (or restarted) after the dashboard.
  useEffect(() => {
    let cancelled = false
    let inFlight = false
    let current: SystemConfig | undefined

    const tick = async () => {
      if (inFlight) return
      inFlight = true
      try {
        if (!current) {
          const list = await api.systems()
          if (cancelled) return
          setSystems(list)
          current = list[0]
          if (!current) return
        }
        const s = await api.status(current.system_id)
        if (!cancelled) {
          setStatus(s)
          setError(null)
        }
      } catch (e) {
        if (!cancelled) {
          setError((e as Error).message)
          setStatus(null) // never show a stale "working" state while the API is unreachable
        }
      } finally {
        inFlight = false
      }
    }

    tick()
    const id = setInterval(tick, POLL_MS)
    return () => {
      cancelled = true
      clearInterval(id)
    }
  }, [])

  const healthById = new Map(status?.services.map((s) => [s.service_id, s]))

  return (
    <div className="page">
      <header className="header">
        <div>
          <h1>FaultProof AI</h1>
          <p className="tagline">Detect. Diagnose. Recover. Verify.</p>
        </div>
        {status && (
          <div className={`verdict ${status.verification_ok ? 'ok' : 'bad'}`}>
            <span className="dot" />
            {status.verification_ok ? 'Checkout flow working' : 'Checkout flow failing'}
            <small>end-to-end check · HTTP {status.verification_status ?? '—'}</small>
          </div>
        )}
      </header>

      {error && (
        <div className="error">
          API error: {error}. Is the backend running on port 8000? Retrying every {POLL_MS / 1000}s…
        </div>
      )}

      {system && (
        <section>
          <h2>
            {system.name} <span className="muted">· {system.system_id}</span>
          </h2>
          <p className="muted">{system.description}</p>
          <div className="grid">
            {system.services.map((svc) => {
              const h = healthById.get(svc.id)
              const state: HealthState = h?.state ?? 'unknown'
              return (
                <article key={svc.id} className={`card state-${state}`}>
                  <div className="card-head">
                    <span className="dot" />
                    <h3>{svc.id}</h3>
                    <span className="kind">{svc.kind}</span>
                  </div>
                  <p className="state">{STATE_LABEL[state]}</p>
                  <dl>
                    <dt>Latency</dt>
                    <dd>{h?.latency_ms != null ? `${h.latency_ms} ms` : '—'}</dd>
                    <dt>Depends on</dt>
                    <dd>{svc.dependencies.join(', ') || '—'}</dd>
                    <dt>Container</dt>
                    <dd>{svc.container ?? '—'}</dd>
                    <dt>Allowed actions</dt>
                    <dd>{svc.allowed_actions.join(', ') || 'none'}</dd>
                  </dl>
                </article>
              )
            })}
          </div>
          {status && <p className="muted small">Last check: {new Date(status.checked_at).toLocaleTimeString()}</p>}
        </section>
      )}
    </div>
  )
}
