import type { KgConnectionDescriptor } from './types.js'

/** The editor accepts a server base (including a proxy prefix) or the REST base. */
export function backendUrl(value: unknown): string {
  if (typeof value !== 'string') throw new Error('Invalid KG address')
  const raw = value.trim()
  if (!/^https?:\/\/[^/]/iu.test(raw) || /[\s\\?#@]/u.test(raw) || /^https?:\/\/[^/]*:(?:\/|$)/iu.test(raw)) {
    throw new Error('Invalid KG address')
  }
  const url = new URL(raw)
  if (url.port === '0') throw new Error('Invalid KG port')
  const prefix = url.pathname.replace(/\/+$/u, '').replace(/\/api\/v1$/u, '')
  return url.origin + prefix
}

/** A single editor field must account for both destinations of a bearer token. */
export function descriptorBackend(descriptor: KgConnectionDescriptor): string {
  const url = backendUrl(descriptor.apiUrl)
  if (descriptor.apiUrl !== url + '/api/v1' || descriptor.mcpUrl.replace(/\/$/u, '') !== url + '/mcp') {
    throw new Error('Inconsistent KG endpoints')
  }
  return url
}

export function isLoopback(url: string): boolean {
  const { hostname } = new URL(url)
  return hostname === 'localhost' || hostname === '[::1]' || /^127\.\d+\.\d+\.\d+$/u.test(hostname)
}

/** Only an explicit port change on the same remote deployment may reuse a grant. */
export function changesRemotePort(from: string, to: string): boolean {
  if (from === to || isLoopback(to)) return false
  const original = new URL(from)
  const next = new URL(to)
  return original.protocol === next.protocol && original.hostname === next.hostname && original.pathname === next.pathname
}
