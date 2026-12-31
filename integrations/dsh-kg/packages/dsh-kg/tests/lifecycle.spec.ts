import { PassThrough } from 'node:stream'
import { resolve } from 'node:path'
import { Context, Service } from '@deepseek-ai/cordis'
import { createVolatile, updateVolatile } from '@deepseek-ai/cosmokit'
import type { Agent } from '@deepseek-ai/dsh-agent'
import type { CredentialKey, CredentialRecord } from '@deepseek-ai/dsh-credentials'
import type { FileSystem } from '@deepseek-ai/dsh-fs'
import { ToolCallId } from '@deepseek-ai/dsh-llm'
import SubprocessRuntime, { type SubprocessHandle, type SubprocessSpawnSpec } from '@deepseek-ai/dsh-subprocess'
import { defineTool } from '@deepseek-ai/dsh-tools'
import { describe, expect, it, vi } from 'vitest'
import * as DshKg from '../src/index.ts'
import type { KgConnectionReport } from '../src/connection/manager.ts'
import type { KgGateway } from '../src/local/gateway.ts'
import { createDocumentTools, kgDeleteApprovalGate } from '../src/tools/documents.ts'
import { resolveConfig } from '../src/config.ts'
import { toolHost } from './tool-host.ts'

class FakeSubprocess extends SubprocessRuntime {
  spawned = 0
  terminated = 0
  engineVersion = '0.1.2'

  async resolveExecutable(): Promise<string> {
    return '/fake/python'
  }

  terminalEnvironment(): never { throw new Error('The KG runtime only uses stdio') }
  spawnTerminal(): never { throw new Error('The KG runtime only uses stdio') }

  spawn(_spec: SubprocessSpawnSpec): SubprocessHandle {
    this.spawned += 1
    const stdin = new PassThrough()
    const stdout = new PassThrough()
    let finish!: (value: { exitCode: number | null; signal: NodeJS.Signals | null }) => void
    const done = new Promise<{ exitCode: number | null; signal: NodeJS.Signals | null }>(resolve => { finish = resolve })
    stdin.on('data', chunk => {
      for (const line of String(chunk).trim().split('\n')) {
        const value = JSON.parse(line)
        if (value.method === 'initialize') {
          stdout.write(`${JSON.stringify({ jsonrpc: '2.0', id: value.id, result: {
            protocolVersion: '1.0', engineDistribution: 'aimlab-sag', engineVersion: this.engineVersion, health: 'available',
            evidenceRead: true, namespaces: ['product-docs'],
          } })}\n`)
        }
        if (value.method === 'shutdown') stdout.write(`${JSON.stringify({ jsonrpc: '2.0', id: value.id, result: {} })}\n`)
      }
    })
    stdin.on('finish', () => finish({ exitCode: 0, signal: null }))
    return {
      stdin, stdout, stderr: undefined, control: undefined, collected: {}, done,
      terminate: () => { this.terminated += 1; finish({ exitCode: null, signal: 'SIGTERM' }) },
      waitForExit: async () => { await done; return true },
    }
  }
}

async function base() {
  const ctx = new Context()
  await ctx.plugin(toolHost)
  await ctx.plugin(FakeSubprocess)
  return ctx as Context & { subprocess: FakeSubprocess }
}

const config = {
  mode: 'embedded' as const,
  pythonCommand: 'python3', envFile: '/config/kg.env', cwd: '/runtime',
  namespaces: [{ id: 'product-docs', label: '产品文档' }],
}

// A focused volatile-config fixture; actual SettingsForms/profile persistence is
// covered by profile.spec.ts against the published host implementation.
class MemorySettingsProvider extends Service {
  constructor(private readonly ownerContext: Context) { super(ownerContext, 'settings') }
  async update(_namespace: string, patch: { connection: unknown }): Promise<void> {
    for (const fiber of this.ownerContext.registry.get(DshKg)?.fibers ?? []) {
      updateVolatile(fiber.config.connection, createVolatile(patch.connection))
    }
  }
}

function localServices(ctx: Context, files: Record<string, string> = {}): void {
  const records = new Map<CredentialKey, CredentialRecord>()
  ctx.provide('credentials', {
    readRecord: (key: CredentialKey) => Promise.resolve(records.get(key)),
    async modifyRecord(key: CredentialKey, mutate: (value: CredentialRecord | undefined) => Promise<CredentialRecord | undefined>) {
      const next = await mutate(records.get(key))
      if (next === undefined) records.delete(key)
      else records.set(key, next)
      return next
    },
    deleteRecord(key: CredentialKey) { records.delete(key); return Promise.resolve() },
  } as unknown as Context['credentials'])
  ctx.provide('fs', {
    resolve: async (path: string) => {
      if (!(path in files)) throw new Error('missing test file')
      return { displayPath: path }
    },
    readText: async (target: { displayPath: string }) => files[target.displayPath],
  } as unknown as FileSystem)
  ctx.provide('attachments', {
    imageLimits: { maxImageBytes: 1024, maxMessageImageBytes: 2048 },
    saveImage: vi.fn(),
  } as never)
}

async function executeTool(ctx: Context, call: { callId: ToolCallId; name: string; arguments: Record<string, unknown>; signal: AbortSignal; agent?: Agent }) {
  const batch = await ctx.tools.execute({
    calls: [{ type: 'tool-call', id: call.callId, name: call.name, arguments: JSON.stringify(call.arguments) }],
    signal: call.signal,
    ...(call.agent === undefined ? {} : { agent: call.agent }),
  })
  return batch.results[0]!.result
}

function fakeAgent(): Agent {
  return { session: { events: [{ type: 'turn/start' }], append: () => ({}) } } as unknown as Agent
}

function deleteGateway(onDelete: () => void): KgGateway {
  return {
    searchPcd: () => Promise.reject(new Error('unused')),
    readFormula: () => Promise.reject(new Error('unused')),
    health: () => Promise.resolve(), ready: () => Promise.resolve(),
    capabilities: () => Promise.reject(new Error('unused')), listSources: () => Promise.resolve([{ id: 'source', name: 'Source' }]),
    createSource: () => Promise.reject(new Error('unused')), search: () => Promise.reject(new Error('unused')),
    read: () => Promise.reject(new Error('unused')), readImage: () => Promise.reject(new Error('unused')), listDocuments: () => Promise.reject(new Error('unused')),
    getDocument: () => Promise.reject(new Error('unused')), uploadFile: () => Promise.reject(new Error('unused')),
    ingestText: () => Promise.reject(new Error('unused')), reprocessDocument: () => Promise.reject(new Error('unused')),
    deleteDocument: () => { onDelete(); return Promise.resolve({ id: 'delete-1', type: 'delete_document', status: 'queued', sourceId: 'source', documentId: 'doc' }) },
  }
}

function managerFor(gateway: KgGateway) {
  const report: KgConnectionReport = {
    status: 'ready', health: true, ready: true, sourceCount: 1,
    descriptor: {
      schemaVersion: 1, name: 'KG', apiUrl: 'http://127.0.0.1:8000/api/v1',
      mcpUrl: 'http://127.0.0.1:8000/mcp/', accessToken: 'token', defaultSourceId: 'source',
    },
    capabilities: { schemaVersion: 1, capabilities: ['documents.delete'], upload: { maxMb: 1, extensions: ['md'] }, defaultSourceId: 'source' },
    gateway,
  }
  return { ensureConnected: () => Promise.resolve(report) }
}

describe('Cordis lifecycle', () => {
  it.each(['a', 'b', 'default'])('advertises only the selected edition’s search features (%s)', async id => {
    const ctx = await base()
    await ctx.plugin(MemorySettingsProvider)
    const enabled = id === 'b'
    const features = enabled ? ['pcd'] : id === 'default' ? ['jev'] : []
    const file = resolve(id, 'connection.json')
    const profile = resolve(id, 'profile.json')
    const origin = 'http://127.0.0.1:8000'
    const instanceId = 'f'.repeat(32)
    localServices(ctx, {
      [file]: JSON.stringify({ schemaVersion: 1, name: 'KG', apiUrl: origin + '/api/v1', mcpUrl: origin + '/mcp/', accessToken: 'unused', instanceId }),
      [profile]: JSON.stringify({ id, features }),
    })
    vi.stubEnv('AIM_EDITION_ID', id)
    vi.stubEnv('SAG_EDITION_FILE', profile)
    vi.stubEnv('SAG_DSH_CONNECTION_FILE', file)
    vi.stubEnv('KG_DSH_CONNECTION_FILE', file)
    vi.stubEnv('SAG_DSH_PUBLIC_URL', origin)
    let initialTools: string[] = []
    const check = vi.fn(async () => {
      initialTools = ctx.tools.getAll().map(tool => tool.name)
      return Response.json({ status: 'ok', edition: id, instanceId, features })
    })
    vi.stubGlobal('fetch', check)
    try {
      const fork = ctx.plugin(DshKg, {})
      await fork
      expect(initialTools).toContain('kg_search')
      expect(initialTools).not.toContain('kg_search_pcd')
      expect(ctx.tools.get('kg_search')).toBeDefined()
      const parameters = JSON.stringify(ctx.tools.get('kg_search')?.parameters)
      expect(parameters).toContain('multi_es_fast')
      expect(/jev/i.test(parameters)).toBe(id === 'default')
      expect(check).toHaveBeenCalledExactlyOnceWith(origin + '/api/v1/system/health', { redirect: 'error', signal: expect.any(AbortSignal) })
      expect(!!ctx.tools.get('kg_search_pcd')).toBe(enabled)
      expect(JSON.stringify((await ctx.systemPrompt.assemble()).sections).includes('kg_search_pcd')).toBe(enabled)
      await fork.dispose()
      expect(ctx.tools.get('kg_search_pcd')).toBeUndefined()
    } finally {
      vi.unstubAllEnvs()
      vi.unstubAllGlobals()
    }
  })

  it('defaults to local mode, starts no sidecar, registers twelve tools, and disposes every contribution', async () => {
    const ctx = await base()
    await ctx.plugin(MemorySettingsProvider)
    localServices(ctx)

    const fork = ctx.plugin(DshKg, {})
    await fork

    expect(ctx.subprocess.spawned).toBe(0)
    expect(ctx.subprocess.terminated).toBe(0)
    expect(ctx.tools.getAll().map(tool => tool.name)).toEqual([
      'kg_status', 'kg_list_sources', 'kg_create_source', 'kg_search', 'kg_read', 'kg_read_image',
      'kg_list_documents', 'kg_get_document', 'kg_reprocess_document', 'kg_delete_document',
      'kg_upload_file', 'kg_ingest_text',
    ])
    expect((await ctx.systemPrompt.assemble()).sections.some(section => section.name === 'tool:dsh-kg')).toBe(true)
    expect(DshKg.KG_LOCAL_SYSTEM_PROMPT).toContain('kg_read_image')

    let unrelatedCalls = 0
    ctx.tools.register(defineTool({
      name: 'unrelated', description: 'Unrelated test tool for waterfall delegation.', parameters: {},
      output: { schema: { type: 'object', additionalProperties: false, properties: {} }, render: () => [] },
      execute: () => { unrelatedCalls += 1; return Promise.resolve({}) },
    }))
    await expect(executeTool(ctx, {
      callId: ToolCallId('unrelated'), name: 'unrelated', arguments: {}, signal: new AbortController().signal,
    })).resolves.toMatchObject({ isError: false })
    expect(unrelatedCalls).toBe(1)

    await fork.dispose()
    expect(ctx.tools.get('kg_search')).toBeUndefined()
    expect(ctx.tools.get('kg_delete_document')).toBeUndefined()
    expect((await ctx.systemPrompt.assemble()).sections.some(section => section.name === 'tool:dsh-kg')).toBe(false)
  })

  it('rejects invalid mode before contributing any KG tools or prompt section', async () => {
    const ctx = await base()
    try {
      await expect(ctx.plugin(DshKg, { mode: 'invalid' } as never)).rejects.toThrow(/mode/)
      expect(ctx.tools.getAll()).toEqual([])
      expect((await ctx.systemPrompt.assemble()).sections.some(section => section.name === 'tool:dsh-kg')).toBe(false)
      expect(ctx.subprocess.spawned).toBe(0)
    } finally { await ctx.fiber.dispose() }
  })

  it('fails closed before delete dispatch and allows exactly one approved execution through the native registry', async () => {
    const ctx = new Context()
    await ctx.plugin(toolHost)
    let deletes = 0
    const local = resolveConfig({})
    if (local.mode !== 'local') throw new Error('expected local config')
    ctx.tools.register(createDocumentTools(managerFor(deleteGateway(() => { deletes += 1 })), local)[3])
    ctx.on('tools/pre-execute', kgDeleteApprovalGate)
    const input = {
      name: 'kg_delete_document', arguments: { document_id: 'doc' }, signal: new AbortController().signal,
    }

    const withoutApproval = await executeTool(ctx, { ...input, callId: ToolCallId('delete-no-approval') })
    expect(withoutApproval.isError).toBe(true)
    expect(deletes).toBe(0)

    const rejectedProvider = ctx.provide('approval', { request: vi.fn().mockResolvedValue('rejected') } as never)
    const rejected = await executeTool(ctx, { ...input, callId: ToolCallId('delete-rejected'), agent: fakeAgent() })
    expect(rejected.isError).toBe(true)
    expect(deletes).toBe(0)
    await rejectedProvider()

    ctx.provide('approval', { request: vi.fn().mockResolvedValue('allowed-once') } as never)
    const allowed = await executeTool(ctx, { ...input, callId: ToolCallId('delete-allowed'), agent: fakeAgent() })
    expect(allowed).toMatchObject({ isError: false, value: { accepted: true, jobId: 'delete-1', type: 'delete_document', status: 'queued' } })
    expect(deletes).toBe(1)
  })

  it('registers exactly two tools after readiness and removes them on unload', async () => {
    const ctx = await base()
    const fork = ctx.plugin(DshKg, config)
    expect(ctx.tools.get('kg_search')).toBeUndefined()
    await fork

    expect(ctx.tools.get('kg_search')?.name).toBe('kg_search')
    expect(ctx.tools.get('kg_read')?.name).toBe('kg_read')
    expect((await ctx.systemPrompt.assemble()).sections.some(section => section.name === 'tool:dsh-kg')).toBe(true)

    await fork.dispose()
    expect(ctx.tools.get('kg_search')).toBeUndefined()
    expect(ctx.tools.get('kg_read')).toBeUndefined()
  })

  it('rolls back without registering tools when readiness fails', async () => {
    const ctx = await base()
    ctx.subprocess.engineVersion = '0.0.2'
    const fork = ctx.plugin(DshKg, config)

    await expect(fork).rejects.toThrow(/0\.1\.2 is required.*reported 0\.0\.2/)
    expect(ctx.tools.get('kg_search')).toBeUndefined()
    expect(ctx.subprocess.terminated).toBe(1)
  })
})
