/* ─────────────────────────────────────────────────────────
 * CLIENT ID
 *
 * The server keeps one viewed chat per client. Without an id, every tab and
 * every device shared one view: opening a chat in one tab moved the others.
 * Each tab gets its own id (sessionStorage, so a reload keeps it and a new tab
 * gets a new one), sent as the X-Agent8088-Client header on every /api request
 * and as client_id on the socket URL.
 * ───────────────────────────────────────────────────────── */

const STORAGE_KEY = 'agent8088.clientId'
export const CLIENT_HEADER = 'X-Agent8088-Client'

let cached = ''

function newId(): string {
  if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
    return 'web-' + crypto.randomUUID().replace(/-/g, '')
  }
  return 'web-' + Math.random().toString(36).slice(2) + Date.now().toString(36)
}

export function getClientId(): string {
  if (cached) return cached
  try {
    cached = sessionStorage.getItem(STORAGE_KEY) || ''
    if (!cached) {
      cached = newId()
      sessionStorage.setItem(STORAGE_KEY, cached)
    }
  } catch {
    // Storage blocked: an id for this page load only.
    cached = newId()
  }
  return cached
}

function isOwnApi(input: RequestInfo | URL): boolean {
  const raw = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
  try {
    const url = new URL(raw, window.location.href)
    return url.origin === window.location.origin && url.pathname.startsWith('/api/')
  } catch {
    return false
  }
}

/** Add the client id to every request this page makes to its own /api. */
export function installClientIdOnFetch(): void {
  const original = window.fetch.bind(window)
  if ((original as { __agent8088Client?: boolean }).__agent8088Client) return
  const wrapped = (input: RequestInfo | URL, init?: RequestInit) => {
    if (!isOwnApi(input)) return original(input, init)
    const headers = new Headers(init?.headers ?? (input instanceof Request ? input.headers : undefined))
    if (!headers.has(CLIENT_HEADER)) headers.set(CLIENT_HEADER, getClientId())
    return original(input, { ...init, headers })
  }
  ;(wrapped as { __agent8088Client?: boolean }).__agent8088Client = true
  window.fetch = wrapped as typeof window.fetch
}
