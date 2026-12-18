import type { ConnectionFetchRoute } from '@deepseek-ai/dsh-client-connection'
import { backendUrl, changesRemotePort, descriptorBackend, isLoopback } from './backend.js'
import { parseConnectionDescriptor } from './descriptor.js'
import type { DiscoveryResult } from './discovery.js'
import { inspectKgConnection, type ConnectionInspection } from './manager.js'
import type { KgConnectionStore } from './store.js'
import type { KgConnectionDescriptor } from './types.js'

interface EditorOptions {
  readonly store: Pick<KgConnectionStore, 'load' | 'save'>
  readonly discover: (signal: AbortSignal, url?: string) => Promise<DiscoveryResult>
  readonly inspect?: (descriptor: KgConnectionDescriptor, signal: AbortSignal) => Promise<ConnectionInspection>
  readonly timeoutMs: number
  readonly onSaved: () => void
}

function reply(body: object, status = 200): Response {
  return Response.json(body, { status, headers: { 'Cache-Control': 'private, no-store' } })
}

function failure(error: string, status = 400): Response {
  // Never forward descriptor fields, parser messages or upstream response bodies.
  return reply({ error }, status)
}

async function candidate(
  options: EditorOptions, input: Record<string, unknown>, signal: AbortSignal,
): Promise<KgConnectionDescriptor | Response> {
  let url: string
  try { url = backendUrl(input.url) } catch { return failure('invalidUrl') }

  if (input.descriptor !== undefined) {
    try {
      const descriptor = parseConnectionDescriptor(input.descriptor)
      if (descriptorBackend(descriptor) !== url) return failure('wrongServer')
      return descriptor
    } catch {
      return failure('invalidFile')
    }
  }
  if (input.source === 'discovered' || (isLoopback(url) && input.source !== 'saved')) {
    // Manual loopback edits query exactly that port, bypassing the platform file.
    const { descriptor } = await options.discover(signal, input.source === 'discovered' ? undefined : url)
    if (!descriptor) return failure('notFound', 502)
    return descriptorBackend(descriptor) === url ? descriptor : failure('wrongServer')
  }
  const saved = await options.store.load()
  if (!saved) return failure('needsFile')
  const from = descriptorBackend(saved)
  if (url === from) return saved
  if (!changesRemotePort(from, url)) return failure('needsFile')
  if (input.confirmFrom !== from) return failure('confirmPort')
  return { ...saved, apiUrl: url + '/api/v1', mcpUrl: url + '/mcp/' }
}

/** Exact routes on the DSH connection transport are restricted to the owner. */
export function connectionEditor(options: EditorOptions): ConnectionFetchRoute {
  let saving = false
  return {
    path: '/api/aim-kg/connection',
    methods: ['GET', 'POST'],
    requestBody: 'buffered',
    async fetch(request) {
      const signal = AbortSignal.any([request.signal, AbortSignal.timeout(options.timeoutMs)])
      try {
        if (request.method === 'GET') {
          const saved = await options.store.load()
          if (saved) return reply({ url: descriptorBackend(saved), source: 'saved' })
          const { descriptor } = await options.discover(signal)
          return reply(descriptor ? { url: descriptorBackend(descriptor), source: 'discovered' } : { source: 'none' })
        }
        if (request.method !== 'POST') return failure('invalidRequest', 405)
        if (request.headers.get('content-type')?.split(';')[0]?.trim().toLowerCase() !== 'application/json') {
          return failure('invalidRequest', 415)
        }
        const body = await request.text()
        if (body.length > 32_768) return failure('invalidFile', 413)
        let input: Record<string, unknown>
        try { input = JSON.parse(body) } catch { return failure('invalidRequest') }
        if (input?.action === 'discover') {
          const { descriptor } = await options.discover(signal)
          return descriptor ? reply({ url: descriptorBackend(descriptor), source: 'discovered' }) : failure('notFound', 404)
        }
        if (input?.action !== 'test' && input?.action !== 'save') return failure('invalidRequest')
        const save = input.action === 'save'
        if (saving) return failure('busy', 409)
        if (save) saving = true
        try {
          const descriptor = await candidate(options, input, signal)
          if (descriptor instanceof Response) return descriptor
          // A fresh, single-target probe, even if the same URL was just tested.
          const result = await (options.inspect ?? inspectKgConnection)(descriptor, signal)
          signal.throwIfAborted()
          if (result.status !== 'ready') {
            if (result.unauthorized) return failure('unauthorized', 422)
            return failure(result.status, 502)
          }
          if (save) {
            try { await options.store.save(descriptor, 'profile') } catch { return failure('saveFailed', 500) }
            options.onSaved()
          }
          return reply({ url: descriptorBackend(descriptor), sourceCount: result.sourceCount, saved: save })
        } finally {
          if (save) saving = false
        }
      } catch {
        if (signal.aborted) return failure('timeout', 504)
        return failure('invalidConfig', 422)
      }
    },
  }
}
