import { basename, dirname, isAbsolute, posix, win32 } from 'node:path'
import type { FileSystem } from '@deepseek-ai/dsh-fs'
import { parseConnectionDescriptor, V1_SERVER_PREFIX } from './descriptor.js'
import { KG_SETUP_COMMAND } from './guidance.js'
import type { KgConnectionDescriptor } from './types.js'

const LOOPBACK_CONNECTION_PATH = '/api/v1/system/dsh-connection'
const LOOPBACK_TIMEOUT_MS = 1_500

/** An HTTP response sufficient to parse a KG connection descriptor. */
export interface DiscoveryHttpResponse {
  readonly ok: boolean
  readonly status: number
  json(): Promise<unknown>
}

/** The injected HTTP boundary used for loopback discovery. */
export type DiscoveryFetch = (url: string, init: { readonly signal: AbortSignal }) => Promise<DiscoveryHttpResponse>

/** One failed discovery candidate with a remediation a caller can present. */
export interface DiscoveryDiagnostic {
  readonly source: 'file' | 'loopback'
  readonly candidate: string
  readonly message: string
  readonly action: string
}

/** A connection found without changing the saved dsh-kg settings. */
export interface DiscoveryResult {
  readonly source: 'file' | 'loopback' | undefined
  readonly descriptor: KgConnectionDescriptor | undefined
  readonly diagnostics: readonly DiscoveryDiagnostic[]
  /** Features confirmed by both the selected profile and the matching API. */
  readonly editionFeatures?: readonly string[]
}

/** The filesystem and network candidates to inspect in their supplied order. */
export interface DiscoverConnectionOptions {
  readonly fs: Pick<FileSystem, 'resolve' | 'readText'>
  readonly paths: readonly string[]
  readonly urls: readonly string[]
  readonly fetch: DiscoveryFetch
}

/** Honour an explicit export before looking for the local server's connection file. */
export function platformConnectionPaths(
  env: Readonly<NodeJS.ProcessEnv>,
  platform: NodeJS.Platform,
  home: string,
): readonly string[] {
  const explicit = env.KG_DSH_CONNECTION_FILE || env[`${V1_SERVER_PREFIX}_DSH_CONNECTION_FILE`]
  if (explicit) return [explicit]
  if (platform === 'win32') {
    const roaming = env.APPDATA || win32.join(home, 'AppData', 'Roaming')
    return [win32.join(roaming, 'AIM-KB', 'connection.json')]
  }
  let configRoot: string
  let directories = ['KG', V1_SERVER_PREFIX]
  if (platform === 'darwin') {
    configRoot = posix.join(home, 'Library', 'Application Support')
  } else {
    configRoot = env.XDG_CONFIG_HOME || posix.join(home, '.config')
    directories = directories.map(directory => directory.toLowerCase())
  }
  return directories.map(directory => posix.join(configRoot, directory, 'dsh-connection.json'))
}

function message(error: unknown): string {
  return error instanceof Error && error.message ? error.message : String(error)
}

function abortIfNeeded(signal: AbortSignal): void {
  if (signal.aborted) throw signal.reason
}

function fileDiagnostic(candidate: string, error: unknown): DiscoveryDiagnostic {
  return {
    source: 'file',
    candidate,
    message: message(error),
    action: `Check the KG connection export at ${candidate} or run ${KG_SETUP_COMMAND}.`,
  }
}

function loopbackDiagnostic(candidate: string, error: unknown): DiscoveryDiagnostic {
  return {
    source: 'loopback',
    candidate,
    message: message(error),
    action: `Start KG for ${candidate} or run ${KG_SETUP_COMMAND} --url <KG loopback URL>.`,
  }
}

function safeLoopbackCandidate(url: string): string {
  try {
    const parsed = new URL(url)
    parsed.username = ''
    parsed.password = ''
    return parsed.toString()
  } catch {
    return url.replace(/(\/\/)[^/?#]*@/, '$1<redacted>@')
  }
}

function connectionEndpoint(url: string): string {
  const parsed = new URL(url)
  if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
    throw new Error('discovery URL must be an http or https URL')
  }
  if (parsed.username || parsed.password) {
    throw new Error('discovery URL must not include a username or password')
  }
  parsed.pathname = parsed.pathname.replace(/\/+$/u, '').replace(/\/api\/v1$/u, '') + LOOPBACK_CONNECTION_PATH
  parsed.search = ''
  parsed.hash = ''
  return parsed.toString()
}

async function fetchJsonWithTimeout(fetch: DiscoveryFetch, url: string, signal: AbortSignal): Promise<unknown> {
  abortIfNeeded(signal)
  const controller = new AbortController()
  let rejectCallerAbort!: (reason?: unknown) => void
  const callerAbort = new Promise<never>((_resolve, reject) => { rejectCallerAbort = reject })
  const abortFromCaller = () => {
    controller.abort(signal.reason)
    rejectCallerAbort(signal.reason)
  }
  signal.addEventListener('abort', abortFromCaller, { once: true })
  let timer: ReturnType<typeof setTimeout> | undefined
  const timeout = new Promise<never>((_resolve, reject) => {
    timer = setTimeout(() => {
      const error = new Error(`timed out after ${LOOPBACK_TIMEOUT_MS}ms`)
      controller.abort(error)
      reject(error)
    }, LOOPBACK_TIMEOUT_MS)
  })
  async function readJson() {
    let response: DiscoveryHttpResponse
    try {
      response = await fetch(url, { signal: controller.signal })
    } catch {
      abortIfNeeded(controller.signal)
      throw new Error('connection failed')
    }
    abortIfNeeded(controller.signal)
    if (!response.ok) {
      const error = new Error(`HTTP ${response.status}`)
      controller.abort(error)
      throw error
    }
    try {
      return await response.json()
    } catch (error) {
      abortIfNeeded(controller.signal)
      throw new Error(error instanceof SyntaxError ? 'invalid JSON response' : 'response body read failed')
    }
  }
  try {
    const value = await Promise.race([readJson(), timeout, callerAbort])
    abortIfNeeded(signal)
    return value
  } finally {
    if (timer !== undefined) clearTimeout(timer)
    signal.removeEventListener('abort', abortFromCaller)
  }
}

/**
 * Inspect connection files before configured loopback URLs, returning the first strict v1 descriptor.
 * Discovery never saves a descriptor; its caller decides whether a valid result should be persisted.
 */
export async function discoverConnection(options: DiscoverConnectionOptions, signal: AbortSignal): Promise<DiscoveryResult> {
  const diagnostics: DiscoveryDiagnostic[] = []
  for (const candidate of options.paths) {
    abortIfNeeded(signal)
    try {
      const target = await options.fs.resolve(candidate, { signal })
      const text = await options.fs.readText(target, signal)
      let value: unknown
      try {
        value = JSON.parse(text)
      } catch (error) {
        throw new Error(`invalid JSON: ${message(error)}`)
      }
      return { source: 'file', descriptor: parseConnectionDescriptor(value), diagnostics }
    } catch (error) {
      if (signal.aborted) throw error
      diagnostics.push(fileDiagnostic(candidate, error))
    }
  }
  for (const url of options.urls) {
    abortIfNeeded(signal)
    let candidate = safeLoopbackCandidate(url)
    try {
      candidate = connectionEndpoint(url)
      const value = await fetchJsonWithTimeout(options.fetch, candidate, signal)
      return { source: 'loopback', descriptor: parseConnectionDescriptor(value), diagnostics }
    } catch (error) {
      if (signal.aborted) throw error
      diagnostics.push(loopbackDiagnostic(candidate, error))
    }
  }
  return { source: undefined, descriptor: undefined, diagnostics }
}

async function readEditionJson(fs: DiscoverConnectionOptions['fs'], path: string, signal: AbortSignal) {
  abortIfNeeded(signal)
  const target = await fs.resolve(path, { signal })
  const text = await fs.readText(target, signal)
  abortIfNeeded(signal)
  const data: unknown = JSON.parse(text)
  if (!data || typeof data !== 'object' || Array.isArray(data)) throw new Error('Invalid edition file')
  return data as Record<string, unknown>
}

/** Tool descriptions are visible before the first anonymous health check. */
export async function editionFeatures(env: NodeJS.ProcessEnv, fs: DiscoverConnectionOptions['fs'], signal: AbortSignal): Promise<string[]> {
  const { AIM_EDITION_ID: id, SAG_EDITION_FILE: profile } = env
  if (!profile) return []
  const selected = await readEditionJson(fs, profile, signal)
  if (selected.id !== id || !Array.isArray(selected.features) || !selected.features.every(feature => typeof feature === 'string')) {
    throw new Error(`dsh-kg: invalid edition ${id} profile`)
  }
  return selected.features
}

/** An edition is pinned to one local export. Check the API before using its token. */
export function editionDiscovery(env: NodeJS.ProcessEnv, fs: DiscoverConnectionOptions['fs']) {
  const { AIM_EDITION_ID: id, SAG_EDITION_FILE: profile, SAG_DSH_CONNECTION_FILE: file, SAG_DSH_PUBLIC_URL: origin } = env
  if (id === undefined && profile === undefined) return
  if (!id || !/^[a-z][a-z0-9-]{0,31}$/u.test(id) || !file || !isAbsolute(file) || file !== env.KG_DSH_CONNECTION_FILE
    || (profile !== undefined && (!isAbsolute(profile) || basename(profile) !== 'profile.json' || basename(dirname(profile)) !== id
      || basename(file) !== 'connection.json' || basename(dirname(file)) !== id))
    || !origin || !/^http:\/\/127\.0\.0\.1:[1-9]\d{0,4}$/u.test(origin)) {
    throw new Error('dsh-kg: incomplete edition configuration')
  }
  return async (signal: AbortSignal): Promise<DiscoveryResult> => {
    const request: DiscoveryFetch = (url, init) => fetch(url, { ...init, redirect: 'error' })
    // A different data root can reuse the same edition and port. Only the
    // selected local export should match the running API's per-start ID.
    let descriptor: KgConnectionDescriptor
    let instanceId: string
    try {
      const { instanceId: exported, ...fields } = await readEditionJson(fs, file, signal)
      if (typeof exported !== 'string' || !/^[a-f0-9]{32}$/u.test(exported)) throw new Error('Invalid instance ID')
      instanceId = exported
      descriptor = parseConnectionDescriptor(fields)
      const expected = new URL(origin).origin
      if (descriptor.apiUrl !== `${expected}/api/v1` || descriptor.mcpUrl !== `${expected}/mcp/`) throw new Error('Unexpected endpoint')
    } catch {
      abortIfNeeded(signal)
      throw new Error(`dsh-kg: check the connection file and restart edition ${id}`)
    }
    let health: unknown
    try {
      health = await fetchJsonWithTimeout(request, `${descriptor.apiUrl}/system/health`, signal)
    } catch (error) {
      abortIfNeeded(signal)
      throw new Error(`dsh-kg: cannot verify edition ${id} health check: ${message(error)}`)
    }
    if (!health || typeof health !== 'object' || !('edition' in health)
      || health.edition !== id || !('status' in health) || health.status !== 'ok'
      || !('instanceId' in health) || health.instanceId !== instanceId) {
      throw new Error(`dsh-kg: cannot verify edition ${id} health response or instance`)
    }
    const result = { source: 'file', descriptor, diagnostics: [] } as const
    if (!profile) return { ...result, editionFeatures: [] }
    let features: string[]
    try {
      features = await editionFeatures({ AIM_EDITION_ID: id, SAG_EDITION_FILE: profile }, fs, signal)
    } catch {
      abortIfNeeded(signal)
      throw new Error(`dsh-kg: cannot read edition ${id} profile`)
    }
    if (!('features' in health)
      || !Array.isArray(health.features) || health.features.length !== features.length
      || new Set(health.features).size !== features.length
      || !health.features.every(feature => typeof feature === 'string' && features.includes(feature))) {
      throw new Error(`dsh-kg: edition ${id} features do not match the health response`)
    }
    return { ...result, editionFeatures: health.features }
  }
}
