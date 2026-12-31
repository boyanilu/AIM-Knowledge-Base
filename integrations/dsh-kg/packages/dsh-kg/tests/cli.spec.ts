import { mkdtemp, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'
import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  isDirectCliEntry,
  runCli,
  type CliIo,
  type CliRuntime,
} from '../src/cli.js'
import { startCliRuntime } from '../src/cli/runtime.js'
import type { ConnectionInspection } from '../src/connection/manager.js'
import { KgConnectionStore } from '../src/connection/store.js'
import type { KgConnectionDescriptor } from '../src/connection/types.js'

const descriptor: KgConnectionDescriptor = {
  schemaVersion: 1,
  name: '本地 KG',
  apiUrl: 'http://127.0.0.1:9000/api/v1',
  mcpUrl: 'http://127.0.0.1:9000/mcp',
  accessToken: 'never-print-this-token',
  defaultSourceId: 'source-1',
}

const ready: ConnectionInspection = {
  status: 'ready',
  health: true,
  ready: true,
  sourceCount: 1,
  capabilities: {
    schemaVersion: 1,
    capabilities: ['search', 'read'],
    upload: { maxMb: 100, extensions: ['.pdf', '.md'] },
  },
  mcp: { tools: ['list_sources', 'read', 'search'], readTool: 'read' },
}

function output(): { io: CliIo; stdout: string[]; stderr: string[] } {
  const stdout: string[] = []
  const stderr: string[] = []
  return {
    io: { stdout: line => stdout.push(line), stderr: line => stderr.push(line) },
    stdout,
    stderr,
  }
}

function dependencies(options: {
  readonly saved?: KgConnectionDescriptor
  readonly discovered?: KgConnectionDescriptor
} = {}) {
  const discovery = vi.fn<CliRuntime['discovery']['discover']>(async () => ({
    source: options.discovered === undefined ? undefined : 'loopback' as const,
    descriptor: options.discovered,
    diagnostics: [],
  }))
  let stored = options.saved
  const store = new KgConnectionStore({
    settings: { get: vi.fn(), update: vi.fn(), replace: vi.fn() },
    credentials: { readRecord: vi.fn(), modifyRecord: vi.fn(), deleteRecord: vi.fn() },
  })
  vi.spyOn(store, 'load').mockImplementation(async () => stored)
  vi.spyOn(store, 'save').mockImplementation(async next => { stored = next })
  const runtime = {
    store,
    discovery: { discover: discovery },
    inspect: vi.fn<NonNullable<CliRuntime['inspect']>>(async () => ready),
    dispose: vi.fn(async () => undefined),
  } satisfies CliRuntime
  return { deps: { createRuntime: async () => runtime }, runtime }
}

describe('dsh-kg CLI', () => {
  describe('edition search', () => {
    afterEach(() => {
      vi.unstubAllEnvs()
      vi.unstubAllGlobals()
    })

    it('hides the command on generic and disabled connections without calling it', async () => {
      const transport = vi.fn()
      vi.stubGlobal('fetch', transport)
      const { deps, runtime } = dependencies({ discovered: descriptor })
      for (const id of [undefined, 'default', 'a']) {
        vi.stubEnv('AIM_EDITION_ID', id)
        const capture = output()
        expect(await runCli(['--help'], capture.io, deps)).toBe(0)
        expect(await runCli(['pcd', '--source-id', 'S1'], capture.io, deps)).not.toBe(0)
        expect([...capture.stdout, ...capture.stderr].join('')).not.toMatch(/pcd/iu)
      }
      expect(runtime.inspect).not.toHaveBeenCalled()
      expect(transport).not.toHaveBeenCalled()
    })

    it('distinguishes discovery errors, help and confirmed feature absence without querying', async () => {
      vi.stubEnv('AIM_EDITION_ID', 'b')
      const { deps, runtime } = dependencies()
      const command = ['pcd', '--source-id', 'S1']
      const unavailable = { createRuntime: async () => { throw new Error('incomplete edition configuration') } }
      expect(await runCli(['pcd', '-h'], output().io, unavailable)).toBe(0)
      expect(await runCli(command, output().io, unavailable)).toBe(1)
      for (const reason of ['connection failed', 'edition b features do not match']) {
        runtime.discovery.discover.mockRejectedValue(new Error(reason))
        const capture = output()
        expect(await runCli(command, capture.io, deps)).toBe(1)
        expect(capture.stderr.join('')).toContain('dsh-kg doctor')
        expect(capture.stderr.join('')).toContain(reason)
        expect(capture.stderr.join('')).not.toContain('未提供此操作')
        expect(await runCli(['pcd', '-h'], capture.io, deps)).toBe(0)
        expect(capture.stdout.join('')).toContain('用法')
      }
      runtime.discovery.discover.mockResolvedValue({ source: 'file', descriptor, diagnostics: [] })
      expect(await runCli(command, output().io, deps)).toBe(1)
      runtime.discovery.discover.mockResolvedValue({ source: 'file', descriptor, diagnostics: [], editionFeatures: [] })
      const capture = output()
      expect(await runCli(['pcd', '-h'], capture.io, deps)).toBe(0)
      expect(capture.stdout.join('')).not.toContain('pcd')
      expect(await runCli(command, capture.io, deps)).toBe(2)
      expect(capture.stderr.join('')).toContain('未提供此操作')
      expect(runtime.inspect).not.toHaveBeenCalled()
    })

    it('cancels the active discovery request at the CLI deadline for help and doctor', async () => {
      vi.stubEnv('AIM_EDITION_ID', 'b')
      const { deps, runtime } = dependencies()
      const requests: AbortSignal[] = []
      runtime.discovery.discover.mockImplementation(signal => new Promise((_resolve, reject) => {
        requests.push(signal)
        signal.addEventListener('abort', () => reject(signal.reason), { once: true })
      }))
      const capture = output()
      const bounded = { ...deps, requestTimeoutMs: 40 }
      expect(await runCli(['pcd', '-h'], capture.io, bounded)).toBe(0)
      expect(await runCli(['doctor'], capture.io, bounded)).toBe(1)
      expect(requests.map(signal => signal.aborted)).toEqual([true, true])
    })

    it('uses the scoped search endpoint, rejects malformed scopes and refuses foreign rows', async () => {
      vi.stubEnv('AIM_EDITION_ID', 'b')
      const { deps, runtime } = dependencies({ discovered: descriptor })
      runtime.discovery.discover.mockResolvedValue({ source: 'file', descriptor, diagnostics: [], editionFeatures: ['pcd'] })
      runtime.inspect.mockResolvedValue({
        ...ready, capabilities: { schemaVersion: 1, capabilities: ['knowledge.search.pcd'] },
      })
      const capture = output()
      const result = (source_id: string) => Response.json({
        document_count: 1, row_count: 2, indexed_documents: 1, incomplete_documents: 0, issues: [],
        group_by: 'document', result_count: 1, next_offset: null,
        hits: [{ source_id, filename: 'x.pdf', simulated: true, index_id: 'internal',
          rows: [{ row_no: 2, outside_range: false, raw: 'raw OCR' }, { row_no: 5, outside_range: true, citation_href: 'untrusted' }] }],
      })
      const transport = vi.fn().mockResolvedValueOnce(result('S1')).mockResolvedValueOnce(result('other'))
      vi.stubGlobal('fetch', transport)
      expect(await runCli(['--help'], capture.io, deps)).toBe(0)
      expect(capture.stdout.pop()).toContain('pcd --source-id')
      expect(runtime.inspect).not.toHaveBeenCalled()
      for (const args of [[], ['--source-id', ''], ['--source-id', 'S1', '--device', '01', '--device', '02']]) {
        expect(await runCli(['pcd', ...args], capture.io, deps)).toBe(1)
      }
      expect(runtime.inspect).not.toHaveBeenCalled()
      expect(transport).not.toHaveBeenCalled()
      const search = ['pcd', '--source-id', 'S1', '--source-id', 'S2', '--device', '002', '--entry-mm', '1.20', '--layer-count', '2']
      runtime.inspect.mockResolvedValueOnce({ ...ready, status: 'unreachable', unauthorized: true })
      expect(await runCli(search, capture.io, deps)).toBe(1)
      expect(capture.stderr.pop()).toContain('知识库页面登录')
      expect(transport).not.toHaveBeenCalled()
      expect(await runCli(search, capture.io, deps)).toBe(0)
      const [address, init] = transport.mock.calls[0]!
      expect(address).toBe(descriptor.apiUrl + '/manufacturing/pcd/search')
      expect(init).toMatchObject({ method: 'POST', redirect: 'error', headers: { Authorization: 'Bearer ' + descriptor.accessToken } })
      expect(JSON.parse(init.body)).toEqual({ source_ids: ['S1', 'S2'], device: '002', entry_mm: '1.20', layer_count: 2, page_size: 10 })
      expect(JSON.parse(capture.stdout[0]!)).toMatchObject({
        hits: [{ source_id: 'S1', row_no: 2, row_numbers: [2, 5], outside_range_rows: [5], simulated: true }],
      })
      expect(await runCli([...search, '--group-by', 'unknown'], capture.io, deps)).toBe(1)
      expect(await runCli(search, capture.io, deps)).toBe(1)
      expect([...capture.stdout, ...capture.stderr].join('')).not.toMatch(/raw OCR|untrusted|internal|other|never-print-this-token/u)
      expect(runtime.store.save).not.toHaveBeenCalled()
    })
  })

  it('recognizes a pnpm bin symlink as the direct CLI entry without treating an import as execution', () => {
    const cliPath = join(tmpdir(), 'profile', 'node_modules', '@aimlab', 'dsh-kg', 'lib', 'cli.js')
    const moduleUrl = pathToFileURL(cliPath).href
    const resolveRealPath = vi.fn((path: string) => path === '/profile/node_modules/.bin/dsh-kg'
      ? cliPath
      : path)

    expect(isDirectCliEntry(moduleUrl, '/profile/node_modules/.bin/dsh-kg', resolveRealPath)).toBe(true)
    expect(isDirectCliEntry(moduleUrl, '/test-runner/vitest.mjs', resolveRealPath)).toBe(false)
    expect(isDirectCliEntry(moduleUrl, undefined, resolveRealPath)).toBe(false)
  })

  it('discovers KG during setup and only saves the ready connection', async () => {
    const { deps, runtime } = dependencies({ discovered: descriptor })
    const captured = output()

    await expect(runCli(['setup'], captured.io, deps)).resolves.toBe(0)

    expect(runtime.discovery.discover).toHaveBeenCalledOnce()
    expect(runtime.store.save).toHaveBeenCalledWith(descriptor)
    expect(runtime.store.save).toHaveBeenCalledOnce()
    expect(captured.stdout.join('')).toContain('KG 已连接')
    expect(captured.stdout.join('')).not.toContain(descriptor.accessToken)
    expect(runtime.dispose).toHaveBeenCalledOnce()
  })

  it('reads an explicit descriptor file and saves it only after the full handshake is ready', async () => {
    const directory = await mkdtemp(join(tmpdir(), 'dsh-kg-cli-'))
    const filename = join(directory, 'kg-dsh.json')
    await writeFile(filename, JSON.stringify(descriptor))
    const { deps, runtime } = dependencies()
    const captured = output()

    await expect(runCli(['setup', filename], captured.io, deps)).resolves.toBe(0)

    expect(runtime.store.save).toHaveBeenCalledWith(descriptor)
    expect(runtime.store.save).toHaveBeenCalledOnce()
    expect(captured.stdout.join('')).toContain('KG 已连接')
  })

  it('rejects URL credentials from an imported descriptor without printing them', async () => {
    const directory = await mkdtemp(join(tmpdir(), 'dsh-kg-cli-userinfo-'))
    const filename = join(directory, 'kg-dsh.json')
    const secret = 'file-password'
    await writeFile(filename, JSON.stringify({ ...descriptor, mcpUrl: `http://user:${secret}@127.0.0.1:9000/mcp/` }))
    const { deps, runtime } = dependencies()
    const captured = output()
    await expect(runCli(['setup', filename], captured.io, deps)).resolves.toBe(1)
    expect(runtime.store.save).not.toHaveBeenCalled()
    expect(captured.stderr.join('')).toContain('username or password')
    expect(captured.stderr.join('')).not.toContain(secret)
  })

  it('probes the supplied loopback URL for its descriptor instead of accepting a token argument', async () => {
    const { deps, runtime } = dependencies({ discovered: descriptor })
    const captured = output()

    await expect(runCli(['setup', '--url', 'http://127.0.0.1:9000'], captured.io, deps)).resolves.toBe(0)

    expect(runtime.discovery.discover).toHaveBeenCalledWith(expect.any(AbortSignal), {
      paths: [],
      urls: ['http://127.0.0.1:9000'],
    })
    expect(captured.stdout.join('')).toContain('KG 已连接')
  })

  it('reports doctor capability details without changing the stored connection', async () => {
    const { deps, runtime } = dependencies({ saved: descriptor })
    const captured = output()

    await expect(runCli(['doctor'], captured.io, deps)).resolves.toBe(0)

    expect(captured.stdout.join('')).toContain('文件上传')
    expect(runtime.store.save).not.toHaveBeenCalled()
  })

  it('uses the profile-reachable setup command when doctor cannot find KG', async () => {
    const { deps } = dependencies()
    const captured = output()

    await expect(runCli(['doctor'], captured.io, deps)).resolves.toBe(1)

    expect(captured.stderr.join('')).toContain('dsh plugin --profile web exec dsh-kg setup')
    expect(captured.stderr.join('')).not.toContain('使用 dsh-kg setup')
  })

  it('keeps actionable string diagnostics while redacting connector tokens', async () => {
    const secret = 'kg_local_never_print_this'
    const { deps, runtime } = dependencies({ saved: descriptor })
    const captured = output()
    runtime.inspect.mockResolvedValue({
      status: 'unreachable',
      health: false,
      ready: false,
      sourceCount: 0,
      errors: [`HTTP 401: renew credentials with Bearer ${secret}; then retry https://kg.test/?access_token=${secret}`],
    })

    await expect(runCli(['doctor'], captured.io, deps)).resolves.toBe(1)

    expect(captured.stderr.join('')).toContain('HTTP 401: renew credentials')
    expect(captured.stderr.join('')).toContain('Bearer <redacted>')
    expect(captured.stderr.join('')).not.toContain(secret)
  })

  it('returns usage code 2 for unsupported arguments', async () => {
    const { deps } = dependencies()
    const captured = output()

    await expect(runCli(['setup', '--token', descriptor.accessToken], captured.io, deps)).resolves.toBe(2)

    expect(captured.stderr.join('')).toContain('用法')
    expect(captured.stderr.join('')).not.toContain(descriptor.accessToken)
  })

  it('bounds a half-open setup handshake and still disposes the runtime', async () => {
    vi.useFakeTimers()
    try {
      const { deps, runtime } = dependencies({ discovered: descriptor })
      runtime.inspect.mockImplementation(() => new Promise(() => undefined))
      const captured = output()
      const running = runCli(['setup'], captured.io, { ...deps, requestTimeoutMs: 25 })
      await vi.advanceTimersByTimeAsync(0)
      await vi.advanceTimersByTimeAsync(25)
      await expect(running).resolves.toBe(1)
      expect(runtime.dispose).toHaveBeenCalledOnce()
      expect(captured.stderr.join('')).toContain('连接 KG 失败')
    } finally {
      vi.useRealTimers()
    }
  })

  it('redacts disposal failures and returns a non-zero code without rejecting', async () => {
    const { deps, runtime } = dependencies({ saved: descriptor })
    runtime.dispose.mockRejectedValue(new Error(`cleanup Bearer ${descriptor.accessToken} at https://u:${descriptor.accessToken}@kg.test/`))
    const captured = output()
    await expect(runCli(['doctor'], captured.io, deps)).resolves.toBe(1)
    expect(captured.stderr.join('')).toContain('清理 dsh-kg 运行环境失败')
    expect(captured.stderr.join('')).not.toContain(descriptor.accessToken)
  })

  it('remembers a newly accepted setup token before disposal closes the store', async () => {
    const oldDescriptor = { ...descriptor, accessToken: 'OLD_SETUP_SECRET' }
    const newDescriptor = { ...descriptor, accessToken: 'NEW_SETUP_SECRET' }
    const { deps, runtime } = dependencies({ saved: oldDescriptor, discovered: newDescriptor })
    let disposed = false
    vi.mocked(runtime.store.load).mockImplementation(async () => {
      if (disposed) throw new Error('store is closed')
      return oldDescriptor
    })
    runtime.dispose.mockImplementation(async () => {
      disposed = true
      throw new Error(`cleanup ${newDescriptor.accessToken}`)
    })
    const captured = output()
    await expect(runCli(['setup'], captured.io, deps)).resolves.toBe(1)
    expect(captured.stderr.join('')).toContain('清理 dsh-kg 运行环境失败')
    expect(captured.stderr.join('')).not.toContain(newDescriptor.accessToken)
  })

  it('retains the command failure while redacting a second disposal failure', async () => {
    const { deps, runtime } = dependencies({ saved: descriptor })
    runtime.inspect.mockRejectedValue(new Error(`command ${descriptor.accessToken}`))
    runtime.dispose.mockRejectedValue(new Error(`dispose ${descriptor.accessToken}`))
    const captured = output()
    await expect(runCli(['doctor'], captured.io, deps)).resolves.toBe(1)
    expect(captured.stderr.join('')).toContain('KG 检查失败')
    expect(captured.stderr.join('')).toContain('清理 dsh-kg 运行环境失败')
    expect(captured.stderr.join('')).not.toContain(descriptor.accessToken)
  })
})

describe('CLI runtime lifecycle', () => {
  it('disposes credentials and settings when registration startup fails', async () => {
    const settingsDisposed = Promise.withResolvers<void>()
    const credentialsDisposed = Promise.withResolvers<void>()
    const settings = { dispose: vi.fn(async () => settingsDisposed.promise) }
    const credentials = { dispose: vi.fn(async () => credentialsDisposed.promise) }
    const registrationFailure = new Error('registration startup failed')

    const starting = startCliRuntime({
      startSettings: async () => settings,
      startCredentials: async () => credentials,
      startRegistration: async () => { throw registrationFailure },
    })

    await vi.waitFor(() => expect(credentials.dispose).toHaveBeenCalledOnce())
    let settled = false
    void starting.catch(() => { settled = true })
    await Promise.resolve()
    expect(settled).toBe(false)
    credentialsDisposed.resolve()
    await vi.waitFor(() => expect(settings.dispose).toHaveBeenCalledOnce())
    settingsDisposed.resolve()
    await expect(starting).rejects.toBe(registrationFailure)

    expect(credentials.dispose).toHaveBeenCalledOnce()
    expect(settings.dispose).toHaveBeenCalledOnce()
  })

  it('continues provider cleanup when registration disposal fails', async () => {
    const settingsDisposed = Promise.withResolvers<void>()
    const credentialsDisposed = Promise.withResolvers<void>()
    const settings = { dispose: vi.fn(async () => settingsDisposed.promise) }
    const credentials = { dispose: vi.fn(async () => credentialsDisposed.promise) }
    const registration = { dispose: vi.fn(async () => { throw new Error('registration disposal failed') }) }
    const lifecycle = await startCliRuntime({
      startSettings: async () => settings,
      startCredentials: async () => credentials,
      startRegistration: async () => ({ layer: registration, store: {} as KgConnectionStore }),
    })

    const disposing = lifecycle.dispose()
    await vi.waitFor(() => expect(credentials.dispose).toHaveBeenCalledOnce())
    let settled = false
    void disposing.catch(() => { settled = true })
    await Promise.resolve()
    expect(settled).toBe(false)
    credentialsDisposed.resolve()
    await vi.waitFor(() => expect(settings.dispose).toHaveBeenCalledOnce())
    settingsDisposed.resolve()
    await expect(disposing).rejects.toThrow('registration disposal failed')

    expect(credentials.dispose).toHaveBeenCalledOnce()
    expect(settings.dispose).toHaveBeenCalledOnce()
  })
})
