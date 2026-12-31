import type { DiscoveryResult } from './discovery.js'
import type { KgCapabilityDescriptor, KgConnectionDescriptor } from './types.js'
import { KgApiClient, KgApiError } from '../local/api-client.js'
import { createKgGateway, type KgGateway } from '../local/gateway.js'
import {
  McpProbeIncompatibleError,
  probeMcp,
  type McpProbeResult,
} from '../local/mcp-probe.js'

/** The only connection states exposed to setup, doctor, and tools. */
export type KgConnectionStatus = 'ready' | 'not-found' | 'unreachable' | 'incompatible'

/** Non-mutating checks made against one candidate connection. */
export interface ConnectionInspection {
  readonly status: KgConnectionStatus
  readonly health: boolean
  readonly ready: boolean
  readonly capabilities?: KgCapabilityDescriptor
  readonly sourceCount: number
  readonly mcp?: McpProbeResult
  readonly unauthorized?: boolean
  readonly errors?: readonly string[]
}

/** A manager result suitable for tools and human-readable doctor output. */
export interface KgConnectionReport extends ConnectionInspection {
  readonly descriptor?: KgConnectionDescriptor
  readonly gateway?: KgGateway
  readonly discovery?: DiscoveryResult
}

/** Read access to the explicitly saved connection; runtime discovery never mutates it. */
export interface KgManagerStore {
  load(): Promise<KgConnectionDescriptor | undefined>
}

/** Injectable connection lifecycle operations. */
export interface KgConnectionManagerDeps {
  readonly store: KgManagerStore
  readonly discover: (signal: AbortSignal) => Promise<DiscoveryResult>
  readonly inspect?: (descriptor: KgConnectionDescriptor, signal: AbortSignal) => Promise<ConnectionInspection>
  readonly gateway?: (descriptor: KgConnectionDescriptor) => KgGateway
  /** Hard deadline for one complete discovery and inspection flight. */
  readonly requestTimeoutMs?: number
  /** Maximum reuse window for a matching validated descriptor and gateway. */
  readonly readyCacheTtlMs?: number
}

/** Run health, readiness, capabilities, source count, and MCP compatibility checks without mutations. */
export async function inspectKgConnection(
  descriptor: KgConnectionDescriptor,
  signal: AbortSignal,
  gateway: KgGateway = createKgGateway(new KgApiClient(descriptor)),
  mcpProbe: (descriptor: KgConnectionDescriptor, signal: AbortSignal, capabilities: readonly string[]) => Promise<McpProbeResult>
    = (candidate, candidateSignal, capabilities) => probeMcp(candidate, candidateSignal, undefined, capabilities),
): Promise<ConnectionInspection> {
  const diagnostics: { unauthorized?: boolean; errors?: string[] } = {}
  function record(error: unknown) {
    if (error instanceof KgApiError && (error.status === 401 || error.status === 403)) diagnostics.unauthorized = true
    const message = error instanceof Error ? error.message : String(error)
    diagnostics.errors ??= []
    diagnostics.errors.push(message.split(descriptor.accessToken).join('<redacted>'))
  }
  let health = false
  try {
    await gateway.health(signal)
    health = true
  } catch (error) {
    record(error)
    return { status: 'unreachable', health, ready: false, sourceCount: 0, ...diagnostics }
  }

  const [readyResult, capabilitiesResult] = await Promise.allSettled([
    gateway.ready(signal),
    gateway.capabilities(signal),
  ])
  if (signal.aborted) throw signal.reason
  const supportsSourceList = capabilitiesResult.status === 'fulfilled'
    && capabilitiesResult.value.capabilities.includes('sources.list')
  const sourcesResult: PromiseSettledResult<readonly unknown[]> = supportsSourceList
    ? await gateway.listSources(signal).then(
      value => ({ status: 'fulfilled', value }),
      reason => ({ status: 'rejected', reason }),
    )
    : { status: 'fulfilled', value: [] }
  if (signal.aborted) throw signal.reason
  const mcpResult: PromiseSettledResult<McpProbeResult> = capabilitiesResult.status === 'fulfilled'
    ? await mcpProbe(descriptor, signal, capabilitiesResult.value.capabilities).then(
      value => ({ status: 'fulfilled', value }),
      reason => ({ status: 'rejected', reason }),
    )
    : { status: 'rejected', reason: capabilitiesResult.reason }
  if (signal.aborted) throw signal.reason
  const ready = readyResult.status === 'fulfilled'
  const capabilities = capabilitiesResult.status === 'fulfilled' ? capabilitiesResult.value : undefined
  const sourceCount = sourcesResult.status === 'fulfilled' ? sourcesResult.value.length : 0
  const mcp = mcpResult.status === 'fulfilled' ? mcpResult.value : undefined
  for (const result of [readyResult, capabilitiesResult, ...(supportsSourceList ? [sourcesResult] : []), ...(capabilitiesResult.status === 'fulfilled' ? [mcpResult] : [])]) {
    if (result.status === 'rejected') record(result.reason)
  }
  let status: KgConnectionStatus
  if (!ready || (supportsSourceList && sourcesResult.status === 'rejected')) {
    status = 'unreachable'
  } else if (capabilitiesResult.status === 'rejected') {
    status = capabilitiesResult.reason instanceof KgApiError ? 'unreachable' : 'incompatible'
  } else if (mcpResult.status === 'rejected') {
    status = mcpResult.reason instanceof McpProbeIncompatibleError ? 'incompatible' : 'unreachable'
  } else {
    status = 'ready'
  }
  return {
    status,
    health,
    ready,
    sourceCount,
    ...(capabilities === undefined ? {} : { capabilities }),
    ...(mcp === undefined ? {} : { mcp }),
    ...diagnostics,
  }
}

function waitForCaller<T>(promise: Promise<T>, signal: AbortSignal): Promise<T> {
  if (signal.aborted) return Promise.reject(signal.reason)
  return new Promise<T>((resolve, reject) => {
    const onAbort = () => reject(signal.reason)
    signal.addEventListener('abort', onAbort, { once: true })
    promise.then(resolve, reject).finally(() => signal.removeEventListener('abort', onAbort)).catch(() => undefined)
  })
}

/** Lazy, single-flight manager for saved and automatically discovered local KG connections. */
export class KgConnectionManager {
  private flight: { readonly key: string; readonly promise: Promise<KgConnectionReport> } | undefined
  private connected: KgConnectionReport | undefined
  private readonly gateway: (descriptor: KgConnectionDescriptor) => KgGateway
  private readonly requestTimeoutMs: number
  private readonly readyCacheTtlMs: number
  private connectedAt = 0
  private generation = 0
  private requestSequence = 0
  private latestAdmittedRequest = 0

  /** @param deps - saved-connection reader, discovery, and optional testable network seams. */
  constructor(private readonly deps: KgConnectionManagerDeps) {
    this.gateway = deps.gateway ?? (descriptor => createKgGateway(new KgApiClient(descriptor)))
    this.requestTimeoutMs = deps.requestTimeoutMs ?? 30_000
    this.readyCacheTtlMs = deps.readyCacheTtlMs ?? 5_000
  }

  private report(descriptor: KgConnectionDescriptor, gateway: KgGateway, inspection: ConnectionInspection, discovery?: DiscoveryResult): KgConnectionReport {
    // A generic saved connection (even to a capable server) never opts into edition tools.
    const available = inspection.capabilities
    if (available && !discovery?.editionFeatures?.includes('pcd')) {
      inspection = { ...inspection, capabilities: {
        ...available, capabilities: available.capabilities.filter(item =>
          item !== 'knowledge.search.pcd' && item !== 'knowledge.citation_preview.pcd'),
      } }
    }
    return {
      ...inspection,
      descriptor,
      gateway,
      ...(discovery === undefined ? {} : { discovery }),
    }
  }

  private async inspectCandidate(
    descriptor: KgConnectionDescriptor,
    signal: AbortSignal,
    assertOwned: () => void,
  ): Promise<{ inspection: ConnectionInspection; gateway: KgGateway }> {
    const gateway = this.gateway(descriptor)
    try {
      const inspection = this.deps.inspect === undefined
        ? await inspectKgConnection(descriptor, signal, gateway)
        : await this.deps.inspect(descriptor, signal)
      assertOwned()
      return { inspection, gateway }
    } catch (error) {
      this.closeDetached(gateway)
      throw error
    }
  }

  private async connect(saved: KgConnectionDescriptor | undefined, signal: AbortSignal, assertOwned: () => void): Promise<KgConnectionReport> {
    let savedInspection: ConnectionInspection | undefined
    if (saved !== undefined) {
      const candidate = await this.inspectCandidate(saved, signal, assertOwned)
      savedInspection = candidate.inspection
      if (savedInspection.status === 'ready') return this.report(saved, candidate.gateway, savedInspection)
      this.closeDetached(candidate.gateway)
    }

    const discovery = await this.deps.discover(signal)
    assertOwned()
    // A failing saved server must never redirect a write to an unrelated KG.
    // A moved instance retains its token. A rotated token retains its endpoints.
    if (discovery.descriptor === undefined || (saved !== undefined
      && discovery.descriptor.accessToken !== saved.accessToken
      && (discovery.descriptor.apiUrl !== saved.apiUrl || discovery.descriptor.mcpUrl !== saved.mcpUrl))) {
      if (saved !== undefined && savedInspection !== undefined) return { ...savedInspection, descriptor: saved, discovery }
      return { status: 'not-found', health: false, ready: false, sourceCount: 0, discovery }
    }

    const candidate = await this.inspectCandidate(discovery.descriptor, signal, assertOwned)
    const report = this.report(discovery.descriptor, candidate.gateway, candidate.inspection, discovery)
    return report
  }

  private deadline<T>(operation: (signal: AbortSignal) => Promise<T>): Promise<T> {
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout> | undefined
    const timeout = new Promise<never>((_resolve, reject) => {
      timer = setTimeout(() => {
        const error = new Error(`dsh-kg: KG connection inspection timed out after ${this.requestTimeoutMs} ms`)
        controller.abort(error)
        reject(error)
      }, this.requestTimeoutMs)
    })
    const running = operation(controller.signal)
    running.catch(() => undefined)
    return Promise.race([running, timeout]).finally(() => {
      if (timer !== undefined) clearTimeout(timer)
    })
  }

  private static fingerprint(descriptor: KgConnectionDescriptor | undefined): string {
    if (descriptor === undefined) return 'discover'
    return JSON.stringify([
      descriptor.schemaVersion, descriptor.name, descriptor.apiUrl, descriptor.mcpUrl,
      descriptor.accessToken, descriptor.defaultSourceId ?? null,
    ])
  }

  private closeDetached(gateway: KgGateway | undefined): void {
    if (gateway?.close === undefined) return
    try {
      const closing = Promise.resolve(gateway.close())
      const bounded = new Promise<void>(resolve => {
        const timer = setTimeout(resolve, Math.min(this.requestTimeoutMs, 1_000))
        timer.unref?.()
      })
      void Promise.race([closing, bounded]).catch(() => undefined)
    } catch {
      // Obsolete optional gateway cleanup cannot invalidate a new ready connection.
    }
  }

  private replaceConnected(report: KgConnectionReport): void {
    const previous = this.connected
    this.connected = report.status === 'ready' ? report : undefined
    this.connectedAt = report.status === 'ready' ? Date.now() : 0
    if (previous?.gateway !== report.gateway) this.closeDetached(previous?.gateway)
    if (report.status !== 'ready') this.closeDetached(report.gateway)
  }

  private reusableConnected(saved: KgConnectionDescriptor | undefined): KgConnectionReport | undefined {
    if (this.connected === undefined || Date.now() - this.connectedAt >= this.readyCacheTtlMs) return undefined
    const matches = saved === undefined
      ? this.connected.discovery?.descriptor !== undefined
      : KgConnectionManager.fingerprint(this.connected.descriptor) === KgConnectionManager.fingerprint(saved)
    return matches ? this.connected : undefined
  }

  /** Use an existing transport for assets from a completed search, without discovery or network probes. */
  get current(): KgConnectionReport | undefined {
    return this.connected
  }

  /** Retire cached assets and in-flight checks as soon as the user switches servers. */
  invalidate(): void {
    ++this.generation
    this.latestAdmittedRequest = ++this.requestSequence
    this.flight = undefined
    this.closeDetached(this.connected?.gateway)
    this.connected = undefined
  }

  /** Load the caller's latest saved descriptor, then share only a matching connection flight. */
  async ensureConnected(signal: AbortSignal): Promise<KgConnectionReport> {
    if (signal.aborted) return Promise.reject(signal.reason)
    const request = ++this.requestSequence
    const admission = this.deadline(async callerDeadlineSignal => {
      const assertCallerActive = () => {
        if (signal.aborted) throw signal.reason
        if (callerDeadlineSignal.aborted) throw callerDeadlineSignal.reason
      }
      const saved = await this.deps.store.load()
      assertCallerActive()
      const key = KgConnectionManager.fingerprint(saved)

      if (request < this.latestAdmittedRequest) {
        const reusable = this.reusableConnected(saved)
        if (reusable !== undefined) return reusable
        if (this.flight?.key === key) return waitForCaller(this.flight.promise, callerDeadlineSignal)
        throw new Error('dsh-kg: connection request was superseded')
      }
      this.latestAdmittedRequest = request

      if (this.flight !== undefined && this.flight.key !== key) {
        ++this.generation
        this.flight = undefined
      }
      const reusable = this.reusableConnected(saved)
      if (reusable !== undefined) return reusable
      if (this.flight?.key === key) return waitForCaller(this.flight.promise, callerDeadlineSignal)

      const generation = ++this.generation
      const promise = this.deadline(async sharedSignal => {
        const assertOwned = () => {
          if (sharedSignal.aborted) throw sharedSignal.reason
          if (generation !== this.generation) throw new Error('dsh-kg: connection flight was superseded')
        }
        let report: KgConnectionReport | undefined
        try {
          report = await this.connect(saved, sharedSignal, assertOwned)
          assertOwned()
          this.replaceConnected(report)
          return report
        } catch (error) {
          if (report?.gateway !== this.connected?.gateway) this.closeDetached(report?.gateway)
          throw error
        }
      })
      const flight = { key, promise }
      this.flight = flight
      promise.finally(() => {
        if (this.flight === flight) this.flight = undefined
      }).catch(() => undefined)
      return waitForCaller(promise, callerDeadlineSignal)
    })
    return waitForCaller(admission, signal)
  }

  /** Re-run only non-mutating connection checks for setup and diagnostics. */
  async doctor(signal: AbortSignal): Promise<KgConnectionReport> {
    if (signal.aborted) return Promise.reject(signal.reason)
    return waitForCaller(this.deadline(async sharedSignal => {
      const assertActive = () => { if (sharedSignal.aborted) throw sharedSignal.reason }
      const saved = await this.deps.store.load()
      assertActive()
      return this.connect(saved, sharedSignal, assertActive)
    }), signal)
  }
}
