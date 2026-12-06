import { useSyncExternalStore } from 'react'

/**
 * One shared Server-Sent Events connection to `/api/events/stream`. The stream only announces that an incident
 * or an agent decision changed (`version` goes up); pages then re-read their data through the normal API.
 * While it is not connected, `connected` is false and every page keeps its periodic refresh.
 */
interface LiveState {
  connected: boolean
  version: number
}

let state: LiveState = { connected: false, version: 0 }
const listeners = new Set<() => void>()
let source: EventSource | null = null
let retry: ReturnType<typeof setTimeout> | null = null

function publish(next: LiveState) {
  state = next
  listeners.forEach((l) => l())
}

function connect() {
  if (source || typeof EventSource === 'undefined') return
  const es = new EventSource('/api/events/stream')
  source = es
  es.addEventListener('hello', () => publish({ ...state, connected: true }))
  es.addEventListener('change', () => publish({ connected: true, version: state.version + 1 }))
  es.onerror = () => {
    publish({ ...state, connected: false })
    if (es.readyState === EventSource.CLOSED) {
      // the browser gave up (e.g. the API was down): try again later, polling covers the gap
      source = null
      retry = setTimeout(() => listeners.size > 0 && connect(), 5000)
    }
  }
}

function subscribe(listener: () => void) {
  listeners.add(listener)
  connect()
  return () => {
    listeners.delete(listener)
    if (listeners.size === 0) {
      source?.close()
      source = null
      if (retry) clearTimeout(retry)
      state = { connected: false, version: state.version }
    }
  }
}

export function useLive(): LiveState {
  return useSyncExternalStore(subscribe, () => state)
}
