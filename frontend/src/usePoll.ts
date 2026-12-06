import { useEffect, useRef, useState } from 'react'
import { useLive } from './useLive'

/** While the live stream is connected, pages that opted in only poll this rarely (the stream tells them when to refresh). */
const LIVE_POLL_MS = 20000

/**
 * Calls `fn` now and then every `ms`, retrying on failure. While the API is unreachable `data`
 * is cleared (a stale "working" state must never be shown) and `error` explains why.
 * `key` identifies what is polled: data fetched for another key is never returned.
 * Pass `fn = null` to pause (e.g. nothing selected yet).
 * With `live: true` the data is also re-read at once whenever the live stream reports a change, and the
 * periodic refresh slows down while that stream is connected (it is the fallback when the stream is not).
 */
export function usePoll<T>(fn: (() => Promise<T>) | null, ms: number, key: string, opts?: { live?: boolean }) {
  const [result, setResult] = useState<{ key: string; data: T | null; error: string | null }>({
    key,
    data: null,
    error: null,
  })
  const fnRef = useRef(fn)
  const tickRef = useRef<() => void>(() => {})
  const enabled = fn !== null
  const live = useLive()
  const useStream = opts?.live === true
  const period = useStream && live.connected ? Math.max(ms, LIVE_POLL_MS) : ms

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
    tickRef.current = tick
    tick()
    const id = setInterval(tick, period)
    return () => {
      cancelled = true
      clearInterval(id)
    }
  }, [period, key, enabled])

  const version = useStream ? live.version : 0
  useEffect(() => {
    if (version > 0) tickRef.current()
  }, [version])

  const current = result.key === key && enabled
  return { data: current ? result.data : null, error: current ? result.error : null }
}
