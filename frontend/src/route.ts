import { useEffect, useState } from 'react'

/** Page address: `#tab/sub?key=value&...` (e.g. `#live/incidents?system=commerce-demo&incident=INC-004`). Old links like `#lab` keep working. */
export interface Route {
  tab: string
  sub: string
  params: Record<string, string>
}

export function parseHash(hash: string): Route {
  const [path, query = ''] = hash.replace(/^#/, '').split('?')
  const [tab = '', sub = ''] = path.split('/')
  return { tab, sub, params: Object.fromEntries(new URLSearchParams(query)) }
}

export function buildHash(tab: string, sub = '', params: Record<string, string | null | undefined> = {}): string {
  const q = new URLSearchParams(Object.entries(params).filter((e): e is [string, string] => !!e[1])).toString()
  return `#${tab}${sub ? `/${sub}` : ''}${q ? `?${q}` : ''}`
}

export function useRoute(): Route {
  const [route, setRoute] = useState(() => parseHash(window.location.hash))
  useEffect(() => {
    const on = () => setRoute(parseHash(window.location.hash))
    window.addEventListener('hashchange', on)
    return () => window.removeEventListener('hashchange', on)
  }, [])
  return route
}

/** Change the address without adding a history entry (used for in-page selections). */
export function replaceHash(hash: string) {
  window.history.replaceState(null, '', hash)
  window.dispatchEvent(new HashChangeEvent('hashchange'))
}
