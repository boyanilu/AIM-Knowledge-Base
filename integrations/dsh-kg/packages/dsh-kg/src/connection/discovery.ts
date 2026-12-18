import { posix, win32 } from 'node:path'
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
}

/** The filesystem and network candidates to inspect in their supplied order. */
export interface DiscoverConnectionOptions {
  readonly fs: Pick<FileSystem, 'resolve' | 'readText'>
  readonly paths: readonly string[]
  readonly urls: readonly string[]
  readonly fetch: DiscoveryFetch
}

function joinForPlatform(platform: NodeJS.Platform, ...parts: string[]): string {
  return (platform === 'win32' ? win32 : posix).join(...parts)
}

/** Honour an explicit export; otherwise try the KG and existing v1 server directories. */
export function platformConnectionPaths(
  env: Readonly<NodeJS.ProcessEnv>,
  platform: NodeJS.Platform,
  home: string,
): readonly string[] {
  const explicit = env.KG_DSH_CONNECTION_FILE || env[`${V1_SERVER_PREFIX}_DSH_CONNECTION_FILE`]
  if (explicit) return [explicit]
  let configRoot: string
  let directories = ['KG', V1_SERVER_PREFIX]
  if (platform === 'darwin') {
    configRoot = posix.join(home, 'Library', 'Application Support')
  } else if (platform === 'win32') {
    configRoot = env.APPDATA || win32.join(home, 'AppData', 'Roaming')
  } else {
    configRoot = env.XDG_CONFIG_HOME || posix.join(home, '.config')
    directories = directories.map(directory => directory.toLowerCase())
  }
  return directories.map(directory => joinForPlatform(platform, configRoot, directory, 'dsh-connection.json'))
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

async function fetchWithTimeout(fetch: DiscoveryFetch, url: string, signal: AbortSignal): Promise<DiscoveryHttpResponse> {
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
  try {
    const response = await Promise.race([fetch(url, { signal: controller.signal }), timeout, callerAbort])
    abortIfNeeded(signal)
    return response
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
      const response = await fetchWithTimeout(options.fetch, candidate, signal)
      if (!response.ok) throw new Error(`HTTP ${response.status}`)
      return { source: 'loopback', descriptor: parseConnectionDescriptor(await response.json()), diagnostics }
    } catch (error) {
      if (signal.aborted) throw error
      diagnostics.push(loopbackDiagnostic(candidate, error))
    }
  }
  return { source: undefined, descriptor: undefined, diagnostics }
}
