import { resolve } from 'node:path'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { FileSystem, FsTarget } from '@deepseek-ai/dsh-fs'
import {
  discoverConnection,
  editionDiscovery,
  platformConnectionPaths,
  type DiscoveryFetch,
} from '../src/connection/discovery.ts'

const descriptor = {
  schemaVersion: 1,
  name: 'Local KG',
  apiUrl: 'http://127.0.0.1:8000/api/v1',
  mcpUrl: 'http://127.0.0.1:8000/mcp/',
  accessToken: 'kg_local_token',
} as const

function aborted(signal: AbortSignal | undefined): void {
  if (signal?.aborted) throw signal.reason
}

function memoryFs(files: Readonly<Record<string, string>>): Pick<FileSystem, 'resolve' | 'readText'> {
  return {
    async resolve(path, options) {
      aborted(options?.signal)
      if (!(path in files)) throw new Error(`not found: ${path}`)
      return { targetKey: path as FsTarget['targetKey'], displayPath: path }
    },
    async readText(target, signal) {
      aborted(signal)
      const content = files[String(target.targetKey)]
      if (content === undefined) throw new Error(`not found: ${target.displayPath}`)
      return content
    },
  }
}

function response(value: unknown, status = 200): ReturnType<DiscoveryFetch> {
  return Promise.resolve({ ok: status >= 200 && status < 300, status, json: async () => value })
}

describe('editionDiscovery', () => {
  const instanceId = '0123456789abcdef'.repeat(2)
  const exported = { ...descriptor, instanceId }
  const file = resolve('a/connection.json')
  const env = {
    AIM_EDITION_ID: 'a', SAG_DSH_PUBLIC_URL: 'http://127.0.0.1:8000',
    SAG_DSH_CONNECTION_FILE: file, KG_DSH_CONNECTION_FILE: file,
  }
  const signal = new AbortController().signal
  afterEach(() => vi.unstubAllGlobals())

  it('checks each export before releasing a token to a tool', async () => {
    const request = vi.fn().mockResolvedValueOnce(await response({ status: 'ok', edition: 'a', instanceId }))
    vi.stubGlobal('fetch', request)
    const discover = editionDiscovery(env, memoryFs({ [file]: JSON.stringify(exported) }))!
    expect((await discover(signal)).descriptor).toEqual(descriptor)
    expect(request).toHaveBeenCalledWith(`${descriptor.apiUrl}/system/health`,
      { signal: expect.any(AbortSignal), redirect: 'error' })
    for (const mismatch of [
      { edition: 'b', instanceId }, { instanceId }, { edition: 'a' }, { edition: 'a', instanceId: 'b'.repeat(32) },
    ]) {
      request.mockResolvedValueOnce(await response({ status: 'ok', ...mismatch }))
      await expect(discover(signal)).rejects.toThrow('cannot verify')
    }
  })

  it('compares default HTTP ports after normalizing the edition origin and export', async () => {
    const origin = 'http://127.0.0.1'
    const request = vi.fn().mockResolvedValue(await response({ status: 'ok', edition: 'a', instanceId }))
    vi.stubGlobal('fetch', request)
    const fs = memoryFs({ [file]: JSON.stringify({ ...exported, apiUrl: origin + '/api/v1', mcpUrl: origin + ':80/mcp/' }) })
    const discover = editionDiscovery({ ...env, SAG_DSH_PUBLIC_URL: origin + ':80' }, fs)!
    expect((await discover(signal)).descriptor?.apiUrl).toBe(origin + '/api/v1')
    expect(request).toHaveBeenCalledOnce()
  })

  it('reports the health stage and edition without parsing an HTTP error as JSON', async () => {
    const json = vi.fn()
    const request = vi.fn().mockResolvedValueOnce({ ok: false, status: 503, json })
      .mockResolvedValueOnce(new Response(''))
      .mockRejectedValueOnce(new Error('fetch failed'))
    vi.stubGlobal('fetch', request)
    const discover = editionDiscovery(env, memoryFs({ [file]: JSON.stringify(exported) }))!
    await expect(discover(signal)).rejects.toThrow(/edition a health check.*HTTP 503/)
    expect(json).not.toHaveBeenCalled()
    await expect(discover(signal)).rejects.toThrow(/edition a health check.*JSON/)
    await expect(discover(signal)).rejects.toThrow(/edition a health check.*connection/)
  })

  it.each(['headers', 'body'])('propagates caller cancellation and deadline while waiting for %s', async phase => {
    vi.useFakeTimers()
    try {
      const pending = () => new Promise(() => undefined)
      const json = vi.fn(pending)
      const request = vi.fn<DiscoveryFetch>(() => phase === 'headers'
        ? new Promise(() => undefined)
        : Promise.resolve({ ok: true, status: 200, json }))
      vi.stubGlobal('fetch', request)
      const discover = editionDiscovery(env, memoryFs({ [file]: JSON.stringify(exported) }))!
      const caller = new AbortController()
      const reason = new Error('cancelled')
      const cancelled = expect(discover(caller.signal)).rejects.toBe(reason)
      await vi.advanceTimersByTimeAsync(1)
      caller.abort(reason)
      await cancelled
      expect(request.mock.calls[0]![1].signal.reason).toBe(reason)
      const expired = expect(discover(signal)).rejects.toThrow(/edition a health check.*timed out/)
      await vi.advanceTimersByTimeAsync(1500)
      await expired
      expect(request.mock.calls[1]![1].signal.aborted).toBe(true)
      expect(json).toHaveBeenCalledTimes(phase === 'headers' ? 0 : 2)
      expect(vi.getTimerCount()).toBe(0)
    } finally {
      vi.useRealTimers()
    }
  })

  it('never tries the network or another connection for a missing or mismatched export', async () => {
    const request = vi.fn()
    vi.stubGlobal('fetch', request)
    expect(editionDiscovery({}, memoryFs({}))).toBeUndefined()
    expect(() => editionDiscovery({ ...env, KG_DSH_CONNECTION_FILE: 'b' }, memoryFs({}))).toThrow('incomplete')
    for (const fs of [
      memoryFs({}), memoryFs({ [file]: 'bad json' }),
      memoryFs({ [file]: JSON.stringify(descriptor) }),
      memoryFs({ [file]: JSON.stringify({ ...descriptor, instanceId: 'Z'.repeat(32) }) }),
      memoryFs({ [file]: JSON.stringify({ ...exported, apiUrl: 'http://127.0.0.1:8001/api/v1' }) }),
      memoryFs({ [file]: JSON.stringify({ ...exported, mcpUrl: 'http://127.0.0.1:8001/mcp/' }) }),
    ]) {
      await expect(editionDiscovery(env, fs)!(signal)).rejects.toThrow('connection file')
    }
    expect(request).not.toHaveBeenCalled()
  })

  it('requires a matching profile and advertised feature before enabling edition tools', async () => {
    const profile = resolve('b/profile.json')
    const exportB = resolve('b/connection.json')
    const fs = memoryFs({ [exportB]: JSON.stringify(exported), [profile]: JSON.stringify({ id: 'b', features: ['pcd'] }) })
    const request = vi.fn().mockResolvedValueOnce(await response({ status: 'ok', edition: 'b', instanceId, features: ['pcd'] }))
      .mockResolvedValueOnce(await response({ status: 'ok', edition: 'b', instanceId, features: [] }))
    vi.stubGlobal('fetch', request)
    expect(() => editionDiscovery({ ...env, SAG_EDITION_FILE: profile }, fs)).toThrow('incomplete')
    const edition = { ...env, AIM_EDITION_ID: 'b', SAG_EDITION_FILE: profile }
    expect(() => editionDiscovery(edition, fs)).toThrow('incomplete')
    const discover = editionDiscovery({ ...edition, SAG_DSH_CONNECTION_FILE: exportB, KG_DSH_CONNECTION_FILE: exportB }, fs)!
    expect((await discover(signal)).editionFeatures).toEqual(['pcd'])
    await expect(discover(signal)).rejects.toThrow('features')
  })
})

describe('platformConnectionPaths', () => {
  it('uses only the shared AIM-KB file on Windows unless explicitly overridden', () => {
    const home = 'C:\\Users\\test'
    const env = { APPDATA: 'D:\\Roaming' }
    expect(platformConnectionPaths(env, 'win32', home)).toEqual(['D:\\Roaming\\AIM-KB\\connection.json'])
    expect(platformConnectionPaths({}, 'win32', home)).toEqual([
      'C:\\Users\\test\\AppData\\Roaming\\AIM-KB\\connection.json',
    ])
    const custom = 'C:\\custom.json'
    expect(platformConnectionPaths({ ...env, SAG_DSH_CONNECTION_FILE: custom }, 'win32', home)).toEqual([custom])
  })

  it('tries the KG directory first on macOS and Linux and honours an explicit file override', () => {
    const previousDirectory = 'SAG'
    expect(platformConnectionPaths({}, 'darwin', '/Users/test')).toEqual([
      '/Users/test/Library/Application Support/KG/dsh-connection.json',
      '/Users/test/Library/Application Support/' + previousDirectory + '/dsh-connection.json',
    ])
    expect(platformConnectionPaths({ XDG_CONFIG_HOME: '/tmp/config' }, 'linux', '/home/test')).toEqual([
      '/tmp/config/kg/dsh-connection.json',
      '/tmp/config/' + previousDirectory.toLowerCase() + '/dsh-connection.json',
    ])
    expect(platformConnectionPaths({ KG_DSH_CONNECTION_FILE: '/tmp/export.json' }, 'linux', '/home/test')).toEqual([
      '/tmp/export.json',
    ])
    const previousOverride = { [previousDirectory + '_DSH_CONNECTION_FILE']: '/tmp/previous.json' }
    expect(platformConnectionPaths(previousOverride, 'linux', '/home/test')).toEqual(['/tmp/previous.json'])
    expect(platformConnectionPaths({ ...previousOverride, KG_DSH_CONNECTION_FILE: '/tmp/new.json' }, 'linux', '/home/test'))
      .toEqual(['/tmp/new.json'])
  })
})

describe('discoverConnection', () => {
  it('loads an existing server descriptor and preserves its opaque credentials and source ID', async () => {
    const previousDirectory = ['s', 'a', 'g'].join('')
    const serverDescriptor = {
      ...descriptor,
      name: previousDirectory.toUpperCase() + ' 知识库',
      accessToken: previousDirectory + '_local_token',
      defaultSourceId: 'source-' + previousDirectory,
    }
    const path = '/tmp/config/' + previousDirectory + '/dsh-connection.json'
    const fetch = vi.fn<DiscoveryFetch>()
    const result = await discoverConnection({
      fs: memoryFs({ [path]: JSON.stringify(serverDescriptor) }),
      paths: platformConnectionPaths({ XDG_CONFIG_HOME: '/tmp/config' }, 'linux', '/home/test'),
      urls: ['http://127.0.0.1:8000'],
      fetch,
    }, new AbortController().signal)
    expect(result.source).toBe('file')
    expect(result.descriptor).toEqual({ ...serverDescriptor, name: 'KG 知识库' })
    expect(fetch).not.toHaveBeenCalled()
  })

  it('returns the first valid file without probing configured loopback URLs', async () => {
    const fetch = vi.fn<DiscoveryFetch>()

    const result = await discoverConnection({
      fs: memoryFs({ '/fixtures/dsh-connection.json': JSON.stringify(descriptor) }),
      paths: ['/fixtures/missing.json', '/fixtures/dsh-connection.json'],
      urls: ['http://127.0.0.1:8000'],
      fetch,
    }, new AbortController().signal)

    expect(result.source).toBe('file')
    expect(result.descriptor).toEqual(descriptor)
    expect(fetch).not.toHaveBeenCalled()
  })

  it('records an invalid file then accepts the first valid loopback descriptor', async () => {
    const fetch = vi.fn<DiscoveryFetch>(async url => {
      expect(url).toBe('http://127.0.0.1:8000/api/v1/system/dsh-connection')
      return response(descriptor)
    })

    const result = await discoverConnection({
      fs: memoryFs({
        '/fixtures/invalid.json': JSON.stringify({ ...descriptor, unexpected: true }),
      }),
      paths: ['/fixtures/invalid.json'],
      urls: ['http://127.0.0.1:8000'],
      fetch,
    }, new AbortController().signal)

    expect(result.source).toBe('loopback')
    expect(result.descriptor).toEqual(descriptor)
    expect(result.diagnostics).toEqual(expect.arrayContaining([
      expect.objectContaining({ source: 'file', candidate: '/fixtures/invalid.json', message: expect.stringMatching(/unknown field/) }),
    ]))
  })

  it('reports every unusable candidate when neither a file nor loopback descriptor is valid', async () => {
    const result = await discoverConnection({
      fs: memoryFs({ '/fixtures/invalid.json': '{' }),
      paths: ['/fixtures/missing.json', '/fixtures/invalid.json'],
      urls: ['http://127.0.0.1:8000'],
      fetch: async () => response({ schemaVersion: 2 }),
    }, new AbortController().signal)

    expect(result).toMatchObject({ source: undefined, descriptor: undefined })
    expect(result.diagnostics).toEqual([
      expect.objectContaining({ source: 'file', candidate: '/fixtures/missing.json', message: expect.stringMatching(/not found/) }),
      expect.objectContaining({ source: 'file', candidate: '/fixtures/invalid.json', message: expect.stringMatching(/JSON/) }),
      expect.objectContaining({ source: 'loopback', candidate: 'http://127.0.0.1:8000/api/v1/system/dsh-connection', message: expect.stringMatching(/schemaVersion 1/) }),
    ])
    for (const diagnostic of result.diagnostics) {
      expect(diagnostic.action).toContain('dsh plugin --profile web exec dsh-kg setup')
      expect(diagnostic.action).not.toContain('run dsh-kg setup')
    }
  })

  it('keeps an invalid loopback candidate actionable instead of throwing from diagnostics', async () => {
    const fetch = vi.fn<DiscoveryFetch>()

    await expect(discoverConnection({
      fs: memoryFs({}),
      paths: [],
      urls: ['not a URL'],
      fetch,
    }, new AbortController().signal)).resolves.toMatchObject({
      source: undefined,
      diagnostics: [expect.objectContaining({ source: 'loopback', candidate: 'not a URL' })],
    })
    expect(fetch).not.toHaveBeenCalled()
  })

  it('rejects loopback userinfo before probing without exposing its token in diagnostics', async () => {
    const secret = 'kg_local_never_log_this'
    const fetch = vi.fn<DiscoveryFetch>()
    const result = await discoverConnection({
      fs: memoryFs({}),
      paths: [],
      urls: [`http://local-user:${secret}@127.0.0.1:8000`],
      fetch,
    }, new AbortController().signal)

    expect(fetch).not.toHaveBeenCalled()
    expect(result.diagnostics).toHaveLength(1)
    const diagnostic = result.diagnostics[0]!
    expect(diagnostic.message).toMatch(/username or password/)
    for (const field of [diagnostic.candidate, diagnostic.message, diagnostic.action]) {
      expect(field).not.toContain(secret)
    }
  })

  it.each(['file', 'loopback'] as const)('rejects descriptor URL userinfo from %s without exposing it', async source => {
    const secret = 'descriptor-password'
    const unsafe = { ...descriptor, apiUrl: `http://user:${secret}@127.0.0.1:8000/api/v1` }
    const result = await discoverConnection({
      fs: memoryFs(source === 'file' ? { '/fixtures/unsafe.json': JSON.stringify(unsafe) } : {}),
      paths: source === 'file' ? ['/fixtures/unsafe.json'] : [],
      urls: source === 'loopback' ? ['http://127.0.0.1:8000'] : [],
      fetch: async () => response(unsafe),
    }, new AbortController().signal)
    expect(result.descriptor).toBeUndefined()
    expect(JSON.stringify(result.diagnostics)).not.toContain(secret)
    expect(JSON.stringify(result.diagnostics)).toContain('username or password')
  })

  it('aborts one slow loopback probe after 1500ms and continues in configured order', async () => {
    vi.useFakeTimers()
    try {
      const fetch = vi.fn<DiscoveryFetch>((url, init) => {
        if (url === 'http://127.0.0.1:8000/api/v1/system/dsh-connection') {
          return new Promise((_resolve, reject) => {
            init.signal.addEventListener('abort', () => reject(init.signal.reason), { once: true })
          })
        }
        return response(descriptor)
      })

      const discovery = discoverConnection({
        fs: memoryFs({}),
        paths: [],
        urls: ['http://127.0.0.1:8000', 'http://localhost:8000'],
        fetch,
      }, new AbortController().signal)
      await vi.advanceTimersByTimeAsync(1500)

      await expect(discovery).resolves.toMatchObject({ source: 'loopback', descriptor })
      expect(fetch.mock.calls.map(([url]) => url)).toEqual([
        'http://127.0.0.1:8000/api/v1/system/dsh-connection',
        'http://localhost:8000/api/v1/system/dsh-connection',
      ])
    } finally {
      vi.useRealTimers()
    }
  })

  it('continues after 1500ms even when a fetch implementation ignores abort', async () => {
    vi.useFakeTimers()
    try {
      const discovery = discoverConnection({
        fs: memoryFs({}),
        paths: [],
        urls: ['http://127.0.0.1:8000', 'http://localhost:8000'],
        fetch: url => url.startsWith('http://127.0.0.1')
          ? new Promise(() => undefined)
          : response(descriptor),
      }, new AbortController().signal)
      await vi.advanceTimersByTimeAsync(1500)

      await expect(discovery).resolves.toMatchObject({ source: 'loopback', descriptor })
    } finally {
      vi.useRealTimers()
    }
  })
})
