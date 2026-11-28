import { useEffect, useRef, useState } from 'react'

/**
 * Calls `fn` now and then every `ms`, retrying on failure. While the API is unreachable `data`
 * is cleared (a stale "working" state must never be shown) and `error` explains why.
 * `key` identifies what is polled: data fetched for another key is never returned.
 * Pass `fn = null` to pause (e.g. nothing selected yet).
 */
export function usePoll<T>(fn: (() => Promise<T>) | null, ms: number, key: string) {
  const [result, setResult] = useState<{ key: string; data: T | null; error: string | null }>({
    key,
    data: null,
    error: null,
  })
  const fnRef = useRef(fn)
  const enabled = fn !== null

  useEffect(() => {
    fnRef.current = fn
  })

  useEffect(() => {
    if (!enabled) return
    let cancelled = false
    let inFlight = false
    const tick = async () => {
      const run = fnRef.current
      if (inFlight || !run) return
      inFlight = true
      try {
        const data = await run()
        if (!cancelled) setResult({ key, data, error: null })
      } catch (e) {
        if (!cancelled) setResult({ key, data: null, error: (e as Error).message })
      } finally {
        inFlight = false
      }
    }
    tick()
    const id = setInterval(tick, ms)
    return () => {
      cancelled = true
      clearInterval(id)
    }
  }, [ms, key, enabled])

  const current = result.key === key && enabled
  return { data: current ? result.data : null, error: current ? result.error : null }
}
