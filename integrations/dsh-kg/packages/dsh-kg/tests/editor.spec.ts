import { describe, expect, it, vi } from 'vitest'
import { connectionEditor } from '../src/connection/editor.ts'
import type { ConnectionInspection } from '../src/connection/manager.ts'
import type { KgConnectionDescriptor } from '../src/connection/types.ts'

const base = 'https://kb.example.test/aim'
const original: KgConnectionDescriptor = {
  schemaVersion: 1, name: 'Remote KG', defaultSourceId: 'notes', accessToken: 'private-token',
  apiUrl: base + '/api/v1', mcpUrl: base + '/mcp/',
}

function editor() {
  const store = { load: vi.fn(async () => original), save: vi.fn(async () => {}) }
  const inspect = vi.fn(async (_descriptor: KgConnectionDescriptor, _signal: AbortSignal): Promise<ConnectionInspection> => ({
    status: 'ready', health: true, ready: true, sourceCount: 3,
  }))
  const discover = vi.fn(async () => ({ source: 'file' as const, descriptor: original, diagnostics: [] }))
  const onSaved = vi.fn()
  const route = connectionEditor({ store, discover, inspect, onSaved, timeoutMs: 1000 })
  const post = async (input: object, type = 'application/json') => {
    const response = await route.fetch(new Request('http://localhost' + route.path, {
      method: 'POST', headers: { 'Content-Type': type }, body: JSON.stringify(input),
    }))
    expect(response.headers.get('cache-control')).toContain('no-store')
    const body = await response.text()
    expect(body).not.toContain(original.accessToken)
    return JSON.parse(body)
  }
  return { store, inspect, discover, onSaved, post }
}

describe('KG connection settings', () => {
  it('keeps discovery and tests read-only and requires confirmation before reusing a remote grant on a new port', async () => {
    const { post, store, inspect, onSaved } = editor()
    const url = 'https://kb.example.test:9443/aim'
    expect(await post({ action: 'discover' })).toEqual({ url: base, source: 'discovered' })
    expect(await post({ action: 'test', url })).toEqual({ error: 'confirmPort' })
    expect(inspect).not.toHaveBeenCalled()
    const change = { url: url + '/api/v1/', confirmFrom: base }
    expect(await post({ action: 'test', ...change })).toEqual({ url, sourceCount: 3, saved: false })
    expect(store.save).not.toHaveBeenCalled()
    expect(await post({ action: 'save', ...change })).toMatchObject({ saved: true })
    const expected = { ...original, apiUrl: url + '/api/v1', mcpUrl: url + '/mcp/' }
    expect(inspect).toHaveBeenCalledTimes(2)
    expect(inspect).toHaveBeenLastCalledWith(expected, expect.any(AbortSignal))
    expect(store.save).toHaveBeenCalledWith(expected, 'profile')
    expect(onSaved).toHaveBeenCalledOnce()
  })

  it('rejects credentials in addresses, mismatched destinations, and cross-site form posts before any probe', async () => {
    const { post, inspect, store } = editor()
    for (const url of ['https://user:pw@kb.example.test', base + '?token=secret', base + '#ref', 'file:///tmp', 'http://[::1]:0']) {
      expect(await post({ action: 'save', url })).toEqual({ error: 'invalidUrl' })
    }
    for (const url of ['https://other.test/aim', 'http://kb.example.test/aim', base + '/other']) {
      expect(await post({ action: 'save', url, confirmFrom: base })).toEqual({ error: 'needsFile' })
    }
    expect(await post({ action: 'save', url: base }, 'text/plain')).toEqual({ error: 'invalidRequest' })
    const descriptor = { ...original, mcpUrl: 'https://other.test/mcp/' }
    expect(await post({ action: 'save', url: base, descriptor })).toEqual({ error: 'invalidFile' })
    expect(await post({ action: 'save', url: 'http://127.0.0.1:8080' })).toEqual({ error: 'wrongServer' })
    expect(inspect).not.toHaveBeenCalled()
    expect(store.save).not.toHaveBeenCalled()
  })

  it('does not fall back on a bad import or expose upstream or storage errors', async () => {
    const { post, store, discover, inspect, onSaved } = editor()
    const input = { action: 'save', url: base, descriptor: original }
    inspect.mockResolvedValueOnce({
      status: 'unreachable', health: true, ready: false, sourceCount: 0, unauthorized: true, errors: [original.accessToken],
    })
    expect(await post(input)).toEqual({ error: 'unauthorized' })
    expect(store.save).not.toHaveBeenCalled()
    store.save.mockRejectedValueOnce(new Error(original.accessToken))
    expect(await post(input)).toEqual({ error: 'saveFailed' })
    expect(onSaved).not.toHaveBeenCalled()
    expect(discover).not.toHaveBeenCalled()
    expect(store.load).not.toHaveBeenCalled()
  })
})
