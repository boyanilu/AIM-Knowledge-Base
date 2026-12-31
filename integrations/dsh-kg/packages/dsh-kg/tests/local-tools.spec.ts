import { assert, describe, expect, it, vi } from 'vitest'
import { AttachmentError } from '@deepseek-ai/dsh-attachment'
import type { FileSystem } from '@deepseek-ai/dsh-fs'
import { validateJsonSchemaValue, type ToolExecutionSuccess, type ToolRunContext } from '@deepseek-ai/dsh-tools'
import type { KgConnectionReport } from '../src/connection/manager.ts'
import type { KgConnectionDescriptor } from '../src/connection/types.ts'
import { Config, resolveConfig } from '../src/config.ts'
import { createKgGateway, type KgGateway } from '../src/local/gateway.ts'
import { encodeLocalEvidenceRef, KgApiClient, KgApiError } from '../src/local/api-client.ts'
import { createDocumentTools, kgDeleteApprovalGate } from '../src/tools/documents.ts'
import { createImageTool } from '../src/tools/image.ts'
import { createIngestTextTool } from '../src/tools/ingest.ts'
import { createPcdTool } from '../src/tools/pcd.ts'
import { createReadTool } from '../src/tools/read.ts'
import { createSearchTool } from '../src/tools/search.ts'
import { createSourceTools } from '../src/tools/sources.ts'
import { createStatusTool } from '../src/tools/status.ts'
import { createUploadTool } from '../src/tools/upload.ts'
import type { ConnectionManager } from '../src/tools/local.ts'

type JsonValue = ToolExecutionSuccess['value']

const descriptor: KgConnectionDescriptor = {
  schemaVersion: 1,
  name: 'My KG',
  apiUrl: 'http://127.0.0.1:8000/api/v1',
  mcpUrl: 'http://127.0.0.1:8000/mcp/',
  accessToken: 'secret-token',
  defaultSourceId: 'default',
}

const config = resolveConfig({ mode: 'local', maxUploadBytes: 12 * 1024 * 1024, maxReadChars: 7 })
assert(config.mode === 'local')
const exec = { signal: new AbortController().signal } as unknown as ToolRunContext
const localRef = encodeLocalEvidenceRef({ v: 1, sourceId: 'default', chunkId: 'chunk-1' })
const allCapabilities = [
  'knowledge.search.pcd',
  'sources.list', 'sources.create', 'knowledge.search', 'knowledge.read', 'knowledge.read.formula',
  'documents.list', 'documents.get', 'documents.upload', 'documents.ingest',
  'documents.reprocess', 'documents.delete',
] as const

function gateway() {
  return {
    close: vi.fn(),
    health: vi.fn(),
    ready: vi.fn(),
    capabilities: vi.fn().mockResolvedValue({
      schemaVersion: 1,
      capabilities: [...allCapabilities],
      upload: { maxMb: 8, extensions: ['md', 'txt'] },
      defaultSourceId: 'default',
    }),
    listSources: vi.fn().mockResolvedValue([
      { id: 'default', name: 'Default' },
      { id: 'other', name: 'Other' },
    ]),
    createSource: vi.fn().mockResolvedValue({ id: 'new', name: 'New' }),
    searchPcd: vi.fn(),
    search: vi.fn().mockResolvedValue({
      query: '上传限制', summary: '', stats: {}, images: [], evidences: [{
        evidenceRef: localRef, sourceId: 'default', sourceName: 'Default', chunkId: 'chunk-1',
        heading: '上传说明', content: '最大 100 MiB', score: 0.91, rank: 1,
      }],
    }),
    read: vi.fn().mockResolvedValue({ sourceId: 'default', chunkId: 'chunk-1', content: '甲😀乙丙丁' }),
    readFormula: vi.fn(),
    readImage: vi.fn().mockResolvedValue({
      imageUrl: 'http://127.0.0.1:8000/api/v1/sources/default/assets/a.assets/images/p1.png?publication=pub-1',
      sourceId: 'default', name: 'p1.png', mediaType: 'image/png', data: new Uint8Array([137, 80, 78, 71]),
    }),
    listDocuments: vi.fn().mockResolvedValue([{ id: 'doc-1', sourceId: 'default', status: 'ready' }]),
    getDocument: vi.fn().mockResolvedValue({ id: 'doc-1', sourceId: 'default', status: 'ready' }),
    uploadFile: vi.fn().mockResolvedValue({ id: 'doc-upload', sourceId: 'default', status: 'pending' }),
    ingestText: vi.fn().mockResolvedValue({ id: 'doc-text', sourceId: 'default', status: 'pending' }),
    reprocessDocument: vi.fn().mockResolvedValue({ id: 'job-1', sourceId: 'default', documentId: 'doc-1', type: 'process_document', status: 'queued' }),
    deleteDocument: vi.fn().mockResolvedValue({ id: 'delete-1', sourceId: 'default', documentId: 'doc-1', type: 'delete_document', status: 'queued' }),
  } satisfies KgGateway
}

function managerWith(connectionGateway: KgGateway, overrides: Partial<KgConnectionReport> = {}): ConnectionManager {
  return {
    ensureConnected: vi.fn().mockResolvedValue({
      status: 'ready', health: true, ready: true, sourceCount: 2,
      descriptor, gateway: connectionGateway,
      capabilities: { schemaVersion: 1, capabilities: [...allCapabilities], upload: { maxMb: 8, extensions: ['md', 'txt'] }, defaultSourceId: 'fresh' },
      ...overrides,
    }),
  } as unknown as ConnectionManager
}

function fakeFs(bytes = new TextEncoder().encode('# note')) {
  return {
    resolve: vi.fn().mockResolvedValue({ targetKey: 'target', displayPath: '/tmp/a.md' }),
    stat: vi.fn().mockResolvedValue({ type: 'file', size: bytes.length, version: 'v1' }),
    readBytes: vi.fn().mockResolvedValue(bytes),
  } as unknown as FileSystem & {
    resolve: ReturnType<typeof vi.fn>
    stat: ReturnType<typeof vi.fn>
    readBytes: ReturnType<typeof vi.fn>
  }
}

function fakeAttachments() {
  return {
    imageLimits: { maxImageBytes: 1024, maxMessageImageBytes: 2048, maxImagePixels: 8192, mediaTypes: ['image/png'] },
    saveImage: vi.fn().mockResolvedValue({
      attachmentId: 'attachment-1', mediaType: 'image/png', bytes: 4, width: 1, height: 1, name: 'p1.png',
    }),
  }
}

function imageSearchFixture(text = '', api = gateway() as KgGateway) {
  const data = new Uint8Array([137, 80, 78, 71])
  const image = (id: string) => ({ type: 'image', attachment: {
    attachmentId: id, mediaType: 'image/png', name: 'private-name.png', width: 1, height: 1, bytes: data.length,
  } })
  const first = image('first')
  const second = image('second')
  const message = (kind: string, content: unknown[]) => ({
    type: 'user/message', surfaceOp: 'append', data: { source: { kind }, content },
  })
  const history = [
    message('user', [image('previous-turn')]),
    { type: 'turn/end' },
    { type: 'turn/start' },
    { type: 'step/start' },
    message('user', [first, { type: 'text', text }, second]),
    { type: 'step/end' },
    { type: 'step/start' },
    message('runtime-context', [image('injected')]),
    { type: 'agent/inbox/spliced', data: { inserted: [message('user', [image('pending')]).data] } },
    { type: 'tool/result', data: { content: [image('tool')] } },
    { type: 'tool/call', data: { callId: 'search' } },
  ]
  const session = {
    id: 'session', isOwnSeq: () => true,
    readEvents: vi.fn(async (from: number) => history.map((item, seq) => ({ ...item, seq })).slice(from)),
  }
  const boundary = { openTurnStartSeq: 2 as number | null, lastStepBoundary: { kind: 'start', seq: 6 } }
  const context = {
    ...exec, callId: 'search', agent: { id: session.id, session, ctx: { get: () => ({ turnBoundaryOf: () => boundary }) } },
  } as unknown as ToolRunContext
  const store = {
    ...fakeAttachments(),
    readImage: vi.fn(async ref => ({ ref, data })),
  }
  const manager = managerWith(api, {
    capabilities: { schemaVersion: 1, capabilities: ['knowledge.search', 'knowledge.search.image'] },
  })
  const search = createSearchTool(manager, config, undefined, store as never)
  return { search, context, store, data, first, second, history, session, boundary, api }
}

describe('current user image search', () => {
  it.each(['', '这张图出自哪篇文献？'])('sends one selected image with the user text "%s" and carries image-only hits', async text => {
    const http = vi.fn<typeof fetch>(async () => Response.json({
      query: text, sections: [], stats: {}, images: [{
        id: 'i', document_id: 'doc', source_id: 'kb', image_url: '/api/v1/sources/kb/assets/a.assets/images/p.png?publication=p',
        chunk_id: 'target', match_kind: 'similar', context_status: 'chunk', reason: 'low_overlap',
      }],
    }))
    const { search, context, store, second, data, session } = imageSearchFixture(text, createKgGateway(new KgApiClient(descriptor, http)))
    const args = { image_index: 2, source_ids: ['kb'], strategy: 'vector', limit: 5, ...(text && { query: 'model rewrite' }) }
    expect(validateJsonSchemaValue(search.parameters, args)).toEqual([])
    const result = await search.execute(args, context)
    expect(session.readEvents).toHaveBeenCalledWith(3)
    expect(store.readImage).toHaveBeenCalledExactlyOnceWith(second.attachment, context.signal)
    expect(http).toHaveBeenCalledExactlyOnceWith(`${descriptor.apiUrl}/search/image`, expect.objectContaining({
      method: 'POST', redirect: 'error', signal: context.signal, headers: { Authorization: 'Bearer secret-token' },
    }))
    const form = http.mock.calls[0]![1]!.body as FormData
    expect(Object.fromEntries(form)).toEqual({ query: text, source_ids: '["kb"]', top_k: '5', strategy: 'vector', file: expect.any(File) })
    const file = form.get('file') as File
    expect(file).toMatchObject({ name: 'query.png', type: 'image/png' })
    expect(new Uint8Array(await file.arrayBuffer())).toEqual(data)
    expect(validateJsonSchemaValue(search.output.schema, result)).toEqual([])
    expect(result).toMatchObject({ query: text, imageIndex: 2, images: [{
      chunkId: 'target', matchKind: 'similar', contextStatus: 'chunk', reason: 'low_overlap',
    }] })
    const [rendered] = search.output.render(args, result as JsonValue)
    assert(rendered?.type === 'text')
    expect(rendered.text).toContain('No text passages matched. Image results follow.')
    expect(rendered.text).toContain('chunk target, match: similar, location: chunk, low_overlap')
    expect(rendered.text).not.toContain('No KG evidence')
  })

  it('rejects unsupported, absent or out-of-scope image inputs without reading media or searching', async () => {
    const { search, context, store, api, boundary, history, session } = imageSearchFixture()
    const legacy = createSearchTool(managerWith(api), config, undefined, store as never)
    await expect(legacy.execute({ image_index: 1 }, context)).rejects.toThrow('knowledge.search.image')
    await expect(search.execute({}, context)).rejects.toThrow('query or image_index')
    for (const index of [0, 3]) await expect(search.execute({ image_index: index }, context)).rejects.toThrow('image_index')
    await expect(search.execute({ image_index: 1 }, { ...context, callId: 'different' as never })).rejects.toThrow('current user')
    history.splice(4, 1)
    await expect(search.execute({ image_index: 1 }, context)).rejects.toThrow('current user')
    session.id = 'different-session'
    await expect(search.execute({ image_index: 1 }, context)).rejects.toThrow('active DSH turn')
    session.id = 'session'
    boundary.openTurnStartSeq = null
    await expect(search.execute({ image_index: 1 }, context)).rejects.toThrow('active DSH turn')
    expect(store.readImage).not.toHaveBeenCalled()
    expect(api.search).not.toHaveBeenCalled()
  })

  it('reports incomplete retrieval without treating it as an empty library', async () => {
    const api = gateway()
    api.search.mockResolvedValue({ query: '', summary: '', evidences: [], images: [], stats: { image_error: 'index_incomplete' } })
    const { search, context } = imageSearchFixture('', api)
    const args = { image_index: 1 }
    const result = await search.execute(args, context)
    expect(result).toMatchObject({ imageIndex: 1, imageError: 'index_incomplete' })
    const [rendered] = search.output.render(args, result as JsonValue)
    assert(rendered?.type === 'text')
    expect(rendered.text).toContain('Image search incomplete (index_incomplete)')
    expect(rendered.text).not.toContain('No KG evidence')
  })

  it('respects byte limits and aborts before sending an image if the host cancels its read', async () => {
    const { search, first, store, context, api, data, boundary } = imageSearchFixture()
    first.attachment.width = 9000
    await expect(search.execute({ image_index: 1 }, context)).rejects.toThrow('pixel limit')
    first.attachment.width = 1
    first.attachment.bytes = store.imageLimits.maxImageBytes + 1
    await expect(search.execute({ image_index: 1 }, context)).rejects.toThrow('size limit')
    expect(store.readImage).not.toHaveBeenCalled()
    const controller = new AbortController()
    const reason = new Error('cancelled by host')
    store.readImage.mockImplementationOnce(async ref => {
      controller.abort(reason)
      return { ref, data }
    })
    await expect(search.execute({ image_index: 2 }, { ...context, signal: controller.signal })).rejects.toBe(reason)
    store.readImage.mockImplementationOnce(async ref => {
      boundary.openTurnStartSeq = null
      return { ref, data }
    })
    await expect(search.execute({ image_index: 2 }, context)).rejects.toThrow('could not verify')
    expect(api.search).not.toHaveBeenCalled()
  })
})

describe('local KG tools', () => {
  it('allows slow first-source setup while preserving read and explicit tool timeouts', () => {
    const manager = managerWith(gateway())
    for (const [input, createMs, readMs] of [
      [{}, 300_000, 30_000],
      [{ requestTimeoutMs: 30_000 }, 30_000, 30_000],
      [{ requestTimeoutMs: 25 }, 25, 25],
    ] as const) {
      const local = resolveConfig(Config(input))
      assert(local.mode === 'local')
      const [list, create] = createSourceTools(manager, local)
      expect(create.timeoutMs).toBe(createMs)
      expect(list.timeoutMs).toBe(readMs)
      expect(createReadTool(manager, local).timeoutMs).toBe(readMs)
    }
  })

  it('lets KG bound a long JEV search while forwarding host cancellation', async () => {
    vi.useFakeTimers()
    const controller = new AbortController()
    const api = gateway()
    api.search.mockImplementation((_request, signal) => new Promise((resolve, reject) => {
      const timer = setTimeout(() => resolve({ query: 'q', summary: '', stats: {}, images: [], evidences: [] }), 35_000)
      signal.addEventListener('abort', () => { clearTimeout(timer); reject(signal.reason) }, { once: true })
    }))
    const tool = createSearchTool(managerWith(api), config)
    const deadline = tool.timeoutMs === undefined ? undefined
      : setTimeout(() => controller.abort(new DOMException('Host tool deadline', 'TimeoutError')), tool.timeoutMs)
    try {
      const result = tool.execute({ query: 'q', strategy: 'multi_jev' }, { ...exec, signal: controller.signal })
        .then(value => ({ value, error: null }), error => ({ value: null, error }))
      await vi.advanceTimersByTimeAsync(35_000)
      const completed = await result
      expect(completed.error).toBeNull()
      expect(completed.value).toMatchObject({ query: 'q', evidences: [] })
      expect(api.search).toHaveBeenCalledWith({ query: 'q', strategy: 'multi_jev' }, controller.signal)
    } finally {
      if (deadline !== undefined) clearTimeout(deadline)
      vi.useRealTimers()
    }
  })

  it('accepts JEV mode and tells the caller when scoring fell back', async () => {
    const api = gateway()
    api.search.mockResolvedValue({ query: 'q', summary: '', images: [], evidences: [], stats: {
      requested_strategy: 'multi_jev', effective_strategy: 'multi_jev', fallback_used: true,
      ranking: { method: 'jev', fallback_reason: 'ranking_timeout' },
    } })
    const tool = createSearchTool(managerWith(api), config)
    validateJsonSchemaValue(tool.parameters, { query: 'q', strategy: 'multi_jev' })
    const result = await tool.execute({ query: 'q', strategy: 'multi_jev' }, exec)
    expect(api.search).toHaveBeenCalledWith({ query: 'q', strategy: 'multi_jev' }, exec.signal)
    expect(result).toMatchObject({ retrieval: { requestedStrategy: 'multi_jev', effectiveStrategy: 'multi_jev', fallbackUsed: true } })
    const output = tool.output.render({ query: 'q', strategy: 'multi_jev' }, result as JsonValue)
    expect(output[0]).toMatchObject({ type: 'text', text: expect.stringContaining('JEV scoring did not complete') })
  })

  it('rejects hidden modes and omits old scoring diagnostics in a customer edition', async () => {
    const api = gateway()
    const tool = createSearchTool(managerWith(api), config, undefined, undefined, ['pcd'])
    await expect(tool.execute({ query: 'q', strategy: 'multi_jev' }, exec)).rejects.toThrow(/invalid arguments.*multi_es_fast/)
    expect(api.search).not.toHaveBeenCalled()
    api.search.mockResolvedValue({ query: 'q', summary: '', images: [], evidences: [], stats: {
      requested_strategy: 'multi_jev', fallback_used: true,
    } })
    const result = await tool.execute({ query: 'q' }, exec)
    expect(result).not.toHaveProperty('retrieval')
  })

  it('keeps ordered exact filters, pagination and source scope in a separate read-only tool', async () => {
    const api = gateway()
    const tool = createPcdTool(managerWith(api), config)
    const args = { source_ids: ['production'], device: '005', entry: 'M1', entry_mm: '1.20', exit: 'M2', exit_mm: '2.10', offset: 2, group_by: 'row' as const }
    api.searchPcd.mockResolvedValue({
      group_by: 'row', result_count: 4,
      indexed_documents: 3, incomplete_documents: 1, issues: [], document_count: 2, row_count: 4,
      hits: [{ code: 'C1', row_no: 3, simulated: true }], next_offset: 3,
    })
    const value = await tool.execute(args, exec)
    expect(api.searchPcd).toHaveBeenCalledWith(args, exec.signal)
    expect(value).toMatchObject({ next_offset: 3, row_count: 4, hits: [{ simulated: true }] })
    expect(api.search).not.toHaveBeenCalled()
    for (const source_ids of [[], [''], ['production', '  '], ['a/b']]) {
      await expect(tool.execute({ ...args, source_ids }, exec)).rejects.toThrow('knowledge base IDs')
    }
    expect(api.searchPcd).toHaveBeenCalledOnce()
  })

  it('publishes twelve explicit tool names with read and write scheduling intent', () => {
    const api = gateway()
    const manager = managerWith(api)
    const fs = fakeFs()
    const tools = [
      createStatusTool(manager, config),
      ...createSourceTools(manager, config),
      createSearchTool(manager, config),
      createReadTool(manager, config),
      createImageTool(manager, config, fakeAttachments() as never),
      ...createDocumentTools(manager, config),
      createUploadTool(manager, config, fs),
      createIngestTextTool(manager, config),
    ]
    expect(tools.map(tool => tool.name)).toEqual([
      'kg_status', 'kg_list_sources', 'kg_create_source', 'kg_search', 'kg_read', 'kg_read_image',
      'kg_list_documents', 'kg_get_document', 'kg_reprocess_document', 'kg_delete_document',
      'kg_upload_file', 'kg_ingest_text',
    ])
    const localSearch = tools.find(tool => tool.name === 'kg_search')!
    expect(Object.keys(localSearch.parameters.properties ?? {})).toEqual(['query', 'image_index', 'source_ids', 'strategy', 'limit'])
    expect(localSearch.parameters.properties).toMatchObject({
      query: { description: expect.stringContaining('titles') },
      image_index: { type: 'integer' },
      source_ids: { type: 'array', items: { type: 'string' }, description: expect.stringContaining('sources[].id') },
      strategy: { enum: ['vector', 'multi', 'multi_es_fast', 'multi_jev'] },
      limit: { type: 'integer', description: expect.stringContaining('top_k') },
    })
    expect(Object.keys((localSearch.output.schema as { properties: Record<string, unknown> }).properties)).toEqual(['query', 'imageIndex', 'imageError', 'retrieval', 'hasMore', 'evidences', 'images'])
    expect(JSON.stringify(localSearch.output.schema)).not.toContain('namespaceId')
    const localRead = tools.find(tool => tool.name === 'kg_read')!
    expect(Object.keys(localRead.parameters.properties ?? {})).toEqual(['evidence_ref', 'offset', 'max_chars'])
    for (const tool of tools) {
      expect(tool.description.length).toBeGreaterThan(20)
      expect(tool.output.schema).toMatchObject({ type: 'object' })
      expect(tool.presentCall).toBeTypeOf('function')
    }
    const schedulingArgs: Record<string, Record<string, unknown>> = {
      kg_search: { query: 'q' }, kg_read: { evidence_ref: 'ref' }, kg_read_image: { image_url: '/api/v1/sources/default/assets/a.assets/images/x.png' },
      kg_get_document: { document_id: 'doc' }, kg_reprocess_document: { document_id: 'doc' },
      kg_delete_document: { document_id: 'doc' }, kg_upload_file: { path: '/tmp/a.md' },
      kg_ingest_text: { text: 'text' }, kg_create_source: { name: 'source' },
    }
    expect(tools.filter(tool => tool.isConcurrencySafe?.(schedulingArgs[tool.name] ?? {} as never)).map(tool => tool.name)).toEqual([
      'kg_status', 'kg_list_sources', 'kg_search', 'kg_read', 'kg_read_image', 'kg_list_documents', 'kg_get_document',
    ])
  })

  it('executes the positive contract of all twelve tools and keeps status transport-free', async () => {
    const api = gateway()
    api.getDocument.mockResolvedValue({
      id: 'doc-1', sourceId: 'fresh', filename: 'note.md', status: 'failed', progress: 50,
      chunkCount: 3, error: 'parse failed', errorLayer: 'parser', errorStage: 'extract',
    })
    api.reprocessDocument.mockResolvedValue({
      id: 'job-1', sourceId: null, documentId: null, type: 'process_document', status: 'queued', progress: 0.25, attempts: 2, error: null,
    })
    const manager = managerWith(api)
    const [listSources, createSource] = createSourceTools(manager, config)
    const [listDocuments, getDocument, reprocess, remove] = createDocumentTools(manager, config)
    type PositiveTool = {
      name: string
      execute(args: unknown, context: ToolRunContext): Promise<unknown>
      output: { schema: Parameters<typeof validateJsonSchemaValue>[0]; render(args: unknown, value: JsonValue): Array<{ type: string; text?: string }> }
      presentCall?(args: unknown): unknown
    }
    const rows: Array<{
      tool: PositiveTool
      args: unknown
      title: string
      kind: string
      renderIncludes: string
      rawInput?: unknown
      locations?: Array<{ path: string }>
    }> = [
      { tool: createStatusTool(manager, config) as unknown as PositiveTool, args: {}, title: 'Check KG status', kind: 'fetch', renderIncludes: 'sourceCount' },
      { tool: listSources as unknown as PositiveTool, args: {}, title: 'List KG knowledge bases', kind: 'read', renderIncludes: 'Default' },
      { tool: createSource as unknown as PositiveTool, args: { name: 'New' }, title: 'Create KG knowledge base', kind: 'edit', rawInput: 'New', renderIncludes: 'new' },
      { tool: createSearchTool(manager, config) as unknown as PositiveTool, args: { query: 'q' }, title: 'Search KG knowledge', kind: 'search', rawInput: 'q', renderIncludes: 'evidence_ref' },
      { tool: createReadTool(manager, config) as unknown as PositiveTool, args: { evidence_ref: localRef }, title: 'Read KG evidence', kind: 'read', rawInput: localRef, renderIncludes: '甲😀乙丙丁' },
      { tool: createImageTool(manager, config, fakeAttachments() as never) as unknown as PositiveTool, args: { image_url: '/api/v1/sources/default/assets/a.assets/images/p1.png', caption: '展厅平面图' }, title: 'Read KG image', kind: 'read', rawInput: '展厅平面图', renderIncludes: '展厅平面图' },
      { tool: listDocuments as unknown as PositiveTool, args: {}, title: 'List KG documents', kind: 'read', renderIncludes: 'doc-1' },
      { tool: getDocument as unknown as PositiveTool, args: { document_id: 'doc-1' }, title: 'Read KG document status', kind: 'read', rawInput: 'doc-1', renderIncludes: 'parse failed' },
      { tool: reprocess as unknown as PositiveTool, args: { document_id: 'doc-1' }, title: 'Reprocess KG document', kind: 'execute', rawInput: 'doc-1', renderIncludes: 'job-1' },
      { tool: remove as unknown as PositiveTool, args: { document_id: 'doc-1' }, title: 'Delete KG document', kind: 'delete', rawInput: 'doc-1', renderIncludes: 'delete-1' },
      { tool: createUploadTool(manager, config, fakeFs()) as unknown as PositiveTool, args: { path: '/tmp/a.md' }, title: 'Upload file to KG', kind: 'edit', rawInput: '/tmp/a.md', locations: [{ path: '/tmp/a.md' }], renderIncludes: 'doc-upload' },
      { tool: createIngestTextTool(manager, config) as unknown as PositiveTool, args: { text: 'hello' }, title: 'Ingest text into KG', kind: 'edit', rawInput: 'hello', renderIncludes: 'doc-text' },
    ]
    expect(rows.map(row => row.tool.name)).toEqual([
      'kg_status', 'kg_list_sources', 'kg_create_source', 'kg_search', 'kg_read', 'kg_read_image', 'kg_list_documents',
      'kg_get_document', 'kg_reprocess_document', 'kg_delete_document', 'kg_upload_file', 'kg_ingest_text',
    ])
    for (const row of rows) {
      const value = await row.tool.execute(row.args, exec)
      expect(validateJsonSchemaValue(row.tool.output.schema, value), row.tool.name).toEqual([])
      const rendered = row.tool.output.render(row.args, value as JsonValue)
      expect(rendered, row.tool.name).toHaveLength(row.tool.name === 'kg_read_image' ? 2 : 1)
      expect(rendered[0], row.tool.name).toMatchObject({ type: 'text' })
      expect(rendered[0]!.text, row.tool.name).toContain(row.renderIncludes)
      if (row.tool.name === 'kg_read_image') expect(rendered[1]).toMatchObject({ type: 'image' })
      expect(row.tool.presentCall?.(row.args), row.tool.name).toEqual({
        card: 'generic', title: row.title, kind: row.kind,
        ...(row.rawInput === undefined ? {} : { rawInput: row.rawInput }),
        ...(row.locations === undefined ? {} : { locations: row.locations }),
      })
      if (row.tool.name === 'kg_status') expect(JSON.stringify(value)).not.toContain('apiUrl')
    }
  })

  it.each([
    ['pending', 0], ['loading', 35], ['ready', 100], ['failed', 60],
  ] as const)('projects real document status %s with integer progress', async (status, progress) => {
    const api = gateway()
    api.getDocument.mockResolvedValue({ id: 'doc-1', sourceId: 'fresh', status, progress })
    const get = createDocumentTools(managerWith(api), config)[1]
    await expect(get.execute({ document_id: 'doc-1' }, exec)).resolves.toMatchObject({ status, progress })
  })

  it.each(['queued', 'running', 'succeeded', 'failed'] as const)('projects real reprocess job status %s', async status => {
    const api = gateway()
    api.reprocessDocument.mockResolvedValue({
      id: `job-${status}`, type: 'process_document', status, sourceId: null, documentId: null,
      progress: status === 'succeeded' ? 1 : 0.5, attempts: 1, error: status === 'failed' ? 'failed' : null,
    })
    const reprocess = createDocumentTools(managerWith(api), config)[2]
    const result = await reprocess.execute({ document_id: 'doc-1' }, exec)
    expect(result).toMatchObject({
      jobId: `job-${status}`, type: 'process_document', status, sourceId: 'fresh', documentId: 'doc-1',
    })
    expect(validateJsonSchemaValue(reprocess.output.schema, result)).toEqual([])
  })

  it('directs restart confirmation to the KG page without exposing or submitting the token', async () => {
    const api = gateway()
    const confirmationToken = 'private-confirmation-token'
    api.reprocessDocument.mockRejectedValue(new KgApiError(
      409, 'document_restart_required', `重新处理需要确认 ${confirmationToken}`, false, 'req-restart', 'api', 'extract',
    ))
    const reprocess = createDocumentTools(managerWith(api), config)[2]
    const error: unknown = await reprocess.execute({ document_id: 'doc-1' }, exec).catch(error => error)
    expect(error).toMatchObject({ message: '请在 KG 页面确认重新处理后重试' })
    expect(String(error)).not.toContain(confirmationToken)
    expect(api.reprocessDocument).toHaveBeenCalledExactlyOnceWith('fresh', 'doc-1', exec.signal)
  })

  it('preserves other structured API errors from document reprocessing', async () => {
    const api = gateway()
    api.reprocessDocument.mockRejectedValue(new KgApiError(
      503, 'dependency_unavailable', '模型服务暂时不可用', true, 'req-outage', 'llm', 'extract',
    ))
    const reprocess = createDocumentTools(managerWith(api), config)[2]
    await expect(reprocess.execute({ document_id: 'doc-1' }, exec)).rejects.toMatchObject({
      status: 503, code: 'dependency_unavailable', retryable: true,
      requestId: 'req-outage', layer: 'llm', stage: 'extract',
    })
  })

  it.each(['queued', 'running', 'succeeded'] as const)('reports HTTP 202 deletion job status %s through the REST gateway', async status => {
    const client = new KgApiClient(descriptor, async (input, init) => {
      expect(String(input)).toBe('http://127.0.0.1:8000/api/v1/sources/fresh/documents/doc-1')
      expect(init).toMatchObject({ method: 'DELETE', signal: exec.signal })
      return new Response(JSON.stringify({
        id: `delete-${status}`, type: 'delete_document', status, source_id: 'fresh', document_id: null,
        progress: status === 'succeeded' ? 1 : 0, attempts: 1, error: null,
        created_at: '2026-10-10T00:00:00Z', started_at: null, finished_at: null,
      }), { status: 202, headers: { 'Content-Type': 'application/json' } })
    })
    const remove = createDocumentTools(managerWith(createKgGateway(client)), config)[3]
    const result = await remove.execute({ document_id: 'doc-1' }, exec)

    expect(result).toEqual({
      accepted: true, jobId: `delete-${status}`, type: 'delete_document', status, sourceId: 'fresh', documentId: 'doc-1',
      progress: status === 'succeeded' ? 1 : 0, attempts: 1, error: null,
    })
    expect(validateJsonSchemaValue(remove.output.schema, result)).toEqual([])
    expect(result).not.toHaveProperty('deleted')
  })

  it('declares integer document progress and strict real reprocess job fields', () => {
    const manager = managerWith(gateway())
    const [, get, reprocess] = createDocumentTools(manager, config)
    expect(validateJsonSchemaValue(get.output.schema, { id: 'doc', status: 'loading', progress: 0.5 })).not.toEqual([])
    expect(validateJsonSchemaValue(reprocess.output.schema, {
      accepted: true, jobId: null, documentId: 'doc', sourceId: 'source', type: 'reprocess', status: 'pending',
    })).not.toEqual([])
  })

  it('uses explicit source, then fresh capability default, descriptor fallback, then the only source', async () => {
    const api = gateway()
    const fs = fakeFs()
    const upload = createUploadTool(managerWith(api), config, fs)
    await upload.execute({ path: '/tmp/a.md', source_id: 'explicit' }, exec)
    expect(api.uploadFile).toHaveBeenLastCalledWith(expect.objectContaining({ sourceId: 'explicit' }), exec.signal)

    await upload.execute({ path: '/tmp/a.md' }, exec)
    expect(api.uploadFile).toHaveBeenLastCalledWith(expect.objectContaining({ sourceId: 'fresh' }), exec.signal)

    const descriptorFallback = createUploadTool(managerWith(api, {
      capabilities: { schemaVersion: 1, capabilities: ['documents.upload'], upload: { maxMb: 8, extensions: ['md'] } },
    }), config, fs)
    await descriptorFallback.execute({ path: '/tmp/a.md' }, exec)
    expect(api.uploadFile).toHaveBeenLastCalledWith(expect.objectContaining({ sourceId: 'default' }), exec.signal)

    const one = gateway()
    one.listSources.mockResolvedValue([{ id: 'only', name: 'Only' }])
    const noDefault = { ...descriptor, defaultSourceId: null }
    const oneUpload = createUploadTool(managerWith(one, {
      descriptor: noDefault,
      capabilities: { schemaVersion: 1, capabilities: ['documents.upload', 'sources.list'], upload: { maxMb: 8, extensions: ['md'] }, defaultSourceId: null },
    }), config, fs)
    await oneUpload.execute({ path: '/tmp/a.md' }, exec)
    expect(one.uploadFile).toHaveBeenLastCalledWith(expect.objectContaining({ sourceId: 'only' }), exec.signal)
  })

  it('returns actionable choices instead of silently selecting one of multiple sources', async () => {
    const api = gateway()
    const noDefault = { ...descriptor, defaultSourceId: null }
    const upload = createUploadTool(managerWith(api, {
      descriptor: noDefault,
      capabilities: { schemaVersion: 1, capabilities: ['documents.upload', 'sources.list'], upload: { maxMb: 8, extensions: ['md', 'txt'] }, defaultSourceId: null },
    }), config, fakeFs())
    await expect(upload.execute({ path: '/tmp/a.md' }, exec)).rejects.toThrow(/指定知识库.*default.*other/)
  })

  it('uploads only an admitted regular file through dsh fs and reports asynchronous acceptance', async () => {
    const api = gateway()
    const fs = fakeFs()
    const upload = createUploadTool(managerWith(api), config, fs)
    const result = await upload.execute({ path: '/tmp/a.md' }, exec)

    expect(fs.resolve).toHaveBeenCalledWith('/tmp/a.md', { signal: exec.signal })
    expect(fs.stat).toHaveBeenCalledWith(expect.anything(), exec.signal)
    expect(fs.readBytes).toHaveBeenCalledWith(expect.anything(), exec.signal, 8 * 1024 * 1024)
    expect(result).toEqual({ accepted: true, documentId: 'doc-upload', sourceId: 'fresh', status: 'pending' })
    expect(JSON.stringify(result)).not.toMatch(/complete|完成/)
  })

  it('rejects directories, over-limit files, and disallowed extensions before reading bytes', async () => {
    const api = gateway()
    const directoryFs = fakeFs()
    directoryFs.stat.mockResolvedValue({ type: 'directory', version: 'v1' })
    await expect(createUploadTool(managerWith(api), config, directoryFs).execute({ path: '/tmp/a.md' }, exec)).rejects.toThrow(/普通文件/)
    expect(directoryFs.readBytes).not.toHaveBeenCalled()

    const largeFs = fakeFs()
    largeFs.stat.mockResolvedValue({ type: 'file', size: 8 * 1024 * 1024 + 1, version: 'v1' })
    await expect(createUploadTool(managerWith(api), config, largeFs).execute({ path: '/tmp/a.md' }, exec)).rejects.toThrow(/8 MiB/)
    expect(largeFs.readBytes).not.toHaveBeenCalled()

    const badExtFs = fakeFs()
    badExtFs.resolve.mockResolvedValue({ targetKey: 'target', displayPath: '/tmp/a.exe' })
    await expect(createUploadTool(managerWith(api), config, badExtFs).execute({ path: '/tmp/a.exe' }, exec)).rejects.toThrow(/md.*txt/)
    expect(badExtFs.readBytes).not.toHaveBeenCalled()
  })

  it('uses both upload limits, admits exact and unknown sizes, enforces the final bound, and maps MIME', async () => {
    const api = gateway()
    const fourByteConfig = resolveConfig({ mode: 'local', maxUploadBytes: 4 })
    assert(fourByteConfig.mode === 'local')
    const exact = fakeFs(new Uint8Array(4))
    await createUploadTool(managerWith(api), fourByteConfig, exact).execute({ path: '/tmp/a.md' }, exec)
    expect(exact.readBytes).toHaveBeenCalledWith(expect.anything(), exec.signal, 4)

    const unknown = fakeFs(new Uint8Array(4))
    unknown.stat.mockResolvedValue({ type: 'file', version: 'v1' })
    await createUploadTool(managerWith(api), fourByteConfig, unknown).execute({ path: '/tmp/a.md' }, exec)
    expect(unknown.readBytes).toHaveBeenCalledWith(expect.anything(), exec.signal, 4)

    const brokenProvider = fakeFs(new Uint8Array(5))
    brokenProvider.stat.mockResolvedValue({ type: 'file', version: 'v1' })
    await expect(createUploadTool(managerWith(api), fourByteConfig, brokenProvider).execute({ path: '/tmp/a.md' }, exec)).rejects.toThrow(/上传上限/)
    expect(api.uploadFile).toHaveBeenCalledTimes(2)

    for (const [ext, expected] of [['md', 'text/markdown'], ['txt', 'text/plain'], ['json', 'application/json'], ['pdf', 'application/pdf'], ['bin', 'application/octet-stream']] as const) {
      const mimeApi = gateway()
      const fs = fakeFs()
      fs.resolve.mockResolvedValue({ targetKey: 'target', displayPath: `/tmp/a.${ext}` })
      const manager = managerWith(mimeApi, {
        capabilities: { schemaVersion: 1, capabilities: ['documents.upload'], upload: { maxMb: 8, extensions: [ext] }, defaultSourceId: 'fresh' },
      })
      await createUploadTool(manager, config, fs).execute({ path: `/tmp/a.${ext}` }, exec)
      expect(mimeApi.uploadFile).toHaveBeenCalledWith(expect.objectContaining({ contentType: expected }), exec.signal)
    }
  })

  it('ingests text and reports accepted without claiming background completion', async () => {
    const api = gateway()
    const ingest = createIngestTextTool(managerWith(api), config)
    await expect(ingest.execute({ text: 'hello', title: 'Note' }, exec)).resolves.toEqual({
      accepted: true, documentId: 'doc-text', sourceId: 'fresh', status: 'pending',
    })
  })

  it('maps local structured search to opaque refs and reads Unicode pages through REST', async () => {
    const api = gateway()
    const manager = managerWith(api)
    const search = createSearchTool(manager, config)
    const found = await search.execute({ query: '上传限制' }, exec)
    expect(api.search).toHaveBeenCalledWith({ query: '上传限制' }, exec.signal)
    expect(found).toMatchObject({ evidences: [{ evidenceRef: localRef, sourceId: 'default', title: '上传说明' }] })

    const read = createReadTool(manager, config)
    const page = await read.execute({ evidence_ref: localRef, offset: 1, max_chars: 2 }, exec)
    expect(api.read).toHaveBeenCalledWith({ evidenceRef: localRef }, exec.signal)
    expect(page).toEqual({ title: 'default/chunk-1', content: '😀乙', offset: 1, nextOffset: 3, totalChars: 5 })
    await expect(read.execute({ evidence_ref: localRef }, exec)).resolves.toMatchObject({ content: '甲😀乙丙丁' })
    await expect(read.execute({ evidence_ref: localRef, offset: 5 }, exec)).resolves.toEqual({
      title: 'default/chunk-1', content: '', offset: 5, totalChars: 5,
    })
    await expect(read.execute({ evidence_ref: 'x'.repeat(4097) }, exec)).rejects.toThrow(/too long/i)

    await expect(search.execute({ query: 'q', strategy: 'vector', source_ids: ['default'], limit: 50 }, exec)).resolves.toBeDefined()
    expect(api.search).toHaveBeenLastCalledWith({ query: 'q', sourceIds: ['default'], strategy: 'vector', topK: 50 }, exec.signal)
    await expect(search.execute({ query: 'q', limit: 51 }, exec)).rejects.toThrow(/50/)
  })

  it('projects image hits and a truncation hint into the model-facing search result', async () => {
    const api = gateway()
    const imageUrl = '/api/v1/sources/default/assets/a.assets/images/p1.png?publication=pub-1'
    api.search.mockResolvedValue({
      query: '平面图', summary: '', stats: { has_more: true },
      images: [{
        id: 'img-1', sourceId: 'default', sourceName: 'Default', documentId: 'doc-1',
        imageUrl, caption: '展厅平面图', heading: '平面图', score: 0.8,
      }],
      evidences: [{
        evidenceRef: localRef, sourceId: 'default', sourceName: 'Default', chunkId: 'chunk-1',
        heading: '平面图', content: '图 1', score: 0.9, rank: 1,
      }],
    })
    const tool = createSearchTool(managerWith(api), config)
    const result = await tool.execute({ query: '平面图' }, exec)
    expect(validateJsonSchemaValue(tool.output.schema, result as JsonValue)).toEqual([])
    expect(result).toMatchObject({ hasMore: true, images: [{ imageUrl, caption: '展厅平面图' }] })
    const rendered = tool.output.render({ query: '平面图' }, result as JsonValue)[0]!
    assert(rendered.type === 'text')
    expect(rendered.text).toContain('More matches exist')
    expect(rendered.text).toContain('展厅平面图')
    expect(rendered.text).toContain(imageUrl)
    expect(rendered.text).not.toContain('![')
  })

  it('downloads a KG image into a durable DSH attachment', async () => {
    const { createImageTool } = await import('../src/tools/image.ts')
    const api = gateway()
    const data = new Uint8Array([137, 80, 78, 71])
    const imageUrl = 'http://127.0.0.1:8000/api/v1/sources/default/assets/a.assets/images/p1.png?publication=pub-1'
    const attachment = {
      attachmentId: 'attachment-1', mediaType: 'image/png' as const,
      bytes: data.length, width: 1, height: 1, name: 'p1.png',
    }
    api.readImage.mockResolvedValue({ imageUrl, sourceId: 'default', name: 'p1.png', mediaType: 'image/png', data })
    const saveImage = vi.fn().mockResolvedValue(attachment)
    const attachments = {
      saveImage,
      imageLimits: { maxImageBytes: 1024, maxMessageImageBytes: 2048 },
    }
    const tool = createImageTool(managerWith(api), config, attachments as never)
    const args = { image_url: imageUrl, caption: '展厅平面图' }

    const result = await tool.execute(args, exec)
    expect(api.readImage).toHaveBeenCalledWith({ imageUrl, maxBytes: 1024 }, exec.signal)
    expect(saveImage).toHaveBeenCalledWith({ data, mediaType: 'image/png', name: 'p1.png' })
    expect(result).toEqual({ title: '展厅平面图', image: attachment })
    expect(tool.output.render(args, result as unknown as JsonValue)).toEqual([
      { type: 'text', text: expect.stringContaining('展厅平面图') },
      { type: 'image', attachment },
    ])
  })

  it('reads a single formula by evidence reference only on an explicit image call', async () => {
    const api = gateway()
    const attachments = fakeAttachments()
    const tool = createImageTool(managerWith(api), config, attachments as never)
    const revision = 'a'.repeat(64)
    const evidence_ref = encodeLocalEvidenceRef({ v: 1, sourceId: 'default', chunkId: 'chunk-1', revision })
    const args = { evidence_ref, formula_index: 2 }
    const legacy = createImageTool(managerWith(api, {
      capabilities: { schemaVersion: 1, capabilities: ['knowledge.read'] },
    }), config, attachments as never)
    await expect(legacy.execute(args, exec)).rejects.toThrow(/knowledge.read.formula/)
    const image = { data: new Uint8Array([1, 2]), mediaType: 'image/jpeg', name: 'formula-2.jpg' }
    api.readFormula.mockResolvedValue(image)
    await expect(tool.execute({ ...args, formula_index: 0 }, exec)).rejects.toThrow(/formula_index/)
    await expect(tool.execute({ ...args, image_url: 'bad' }, exec)).rejects.toThrow(/formula_index/)
    expect(api.readFormula).not.toHaveBeenCalled()
    const value = await tool.execute(args, exec)
    expect(api.readFormula).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({
      sourceId: 'default', chunkId: 'chunk-1', index: 2, revision,
    }), exec.signal)
    expect(api.readImage).not.toHaveBeenCalled()
    expect(attachments.saveImage).toHaveBeenCalledWith(image)
    expect(tool.output.render(args, value as unknown as JsonValue)[1]).toMatchObject({ type: 'image' })
    api.readFormula.mockRejectedValueOnce(new KgApiError(409, 'conflict', 'stale', false, undefined, undefined, undefined))
    await expect(tool.execute(args, exec)).rejects.toThrow(/Search again/)
    expect(attachments.saveImage).toHaveBeenCalledOnce()
  })

  it('preserves image attachment failures instead of reporting a KG disconnect', async () => {
    const api = gateway()
    const attachments = fakeAttachments()
    attachments.saveImage.mockRejectedValue(new AttachmentError('图片像素超过限制', 'IMAGE_TOO_MANY_PIXELS'))
    const tool = createImageTool(managerWith(api), config, attachments as never)

    const error = await tool.execute({
      image_url: '/api/v1/sources/default/assets/a.assets/images/p1.png',
    }, exec).catch((caught: unknown) => caught)
    assert.instanceOf(error, AttachmentError)
    expect(error).toMatchObject({ code: 'IMAGE_TOO_MANY_PIXELS', message: '图片像素超过限制' })
    expect(error.message).not.toContain('KG 连接已中断')
  })

  it('labels a read page with the chunk heading when KG returns one', async () => {
    const api = gateway()
    api.read.mockResolvedValue({ sourceId: 'default', sourceName: 'Default', chunkId: 'chunk-1', heading: '上传说明', content: '最大 100 MiB' })
    const read = createReadTool(managerWith(api), config)
    await expect(read.execute({ evidence_ref: localRef }, exec)).resolves.toMatchObject({ title: '上传说明 (chunk-1)' })
  })

  it('caps local read pages by configuration and emits continuation only when content remains', async () => {
    const api = gateway()
    api.read.mockResolvedValue({ sourceId: 'default', chunkId: 'chunk-1', content: '甲😀乙丙丁戊己庚辛壬' })
    const read = createReadTool(managerWith(api), config)
    const first = await read.execute({ evidence_ref: localRef, max_chars: 100 }, exec)
    expect(first).toEqual({
      title: 'default/chunk-1', content: '甲😀乙丙丁戊己', offset: 0, nextOffset: 7, totalChars: 10,
    })
    const last = await read.execute({ evidence_ref: localRef, offset: 7, max_chars: 100 }, exec)
    expect(last).toEqual({
      title: 'default/chunk-1', content: '庚辛壬', offset: 7, totalChars: 10,
    })
    const firstPage = read.output.render({}, first as JsonValue)[0]!
    const lastPage = read.output.render({}, last as JsonValue)[0]!
    assert(firstPage.type === 'text' && lastPage.type === 'text')
    expect(firstPage.text).toContain('offset=7')
    expect(firstPage.text).not.toContain('kg_search')
    expect(lastPage.text).not.toContain('offset=')
    expect(lastPage.text).toContain('kg_search')
  })

  it('uses the fixed actionable message and never leaks a connection token', async () => {
    const manager = { ensureConnected: vi.fn().mockResolvedValue({ status: 'not-found', health: false, ready: false, sourceCount: 0 }) } as unknown as ConnectionManager
    const tool = createStatusTool(manager, config)
    await expect(tool.execute({}, exec)).rejects.toThrow('没有发现正在运行的 KG。请先启动 KG 后重试；也可运行 dsh plugin --profile web exec dsh-kg setup 重新发现。')

    const unreachable = managerWith(gateway(), { status: 'unreachable', errors: [`fetch failed ${descriptor.accessToken}`] })
    await expect(createStatusTool(unreachable, config).execute({}, exec)).rejects.not.toThrow(descriptor.accessToken)
    const fresh = managerWith(gateway(), {
      status: 'unreachable', unauthorized: true, discovery: { source: 'file', descriptor, diagnostics: [], editionFeatures: [] },
    })
    await expect(createStatusTool(fresh, config).execute({}, exec)).rejects.toThrow('知识库页面登录')
  })

  it('connects before validating every tool and gives all twelve the same not-found recovery', async () => {
    type Executable = { execute(args: unknown, context: ToolRunContext): Promise<unknown> }
    const missing = { ensureConnected: vi.fn().mockResolvedValue({ status: 'not-found', health: false, ready: false, sourceCount: 0 }) } as unknown as ConnectionManager
    const calls: Array<{ tool: Executable; args: unknown }> = [
      { tool: createStatusTool(missing, config) as unknown as Executable, args: {} },
      { tool: createSourceTools(missing, config)[0] as unknown as Executable, args: {} },
      { tool: createSourceTools(missing, config)[1] as unknown as Executable, args: { name: '' } },
      { tool: createSearchTool(missing, config) as unknown as Executable, args: { query: '' } },
      { tool: createReadTool(missing, config) as unknown as Executable, args: { evidence_ref: '' } },
      { tool: createImageTool(missing, config, fakeAttachments() as never) as unknown as Executable, args: { image_url: '' } },
      { tool: createDocumentTools(missing, config)[0] as unknown as Executable, args: {} },
      { tool: createDocumentTools(missing, config)[1] as unknown as Executable, args: { document_id: 'd' } },
      { tool: createDocumentTools(missing, config)[2] as unknown as Executable, args: { document_id: 'd' } },
      { tool: createDocumentTools(missing, config)[3] as unknown as Executable, args: { document_id: 'd' } },
      { tool: createUploadTool(missing, config, fakeFs()) as unknown as Executable, args: { path: '/tmp/a.md' } },
      { tool: createIngestTextTool(missing, config) as unknown as Executable, args: { text: '' } },
    ]
    for (const call of calls) await expect(call.tool.execute(call.args, exec)).rejects.toThrow('没有发现正在运行的 KG')
    expect(missing.ensureConnected).toHaveBeenCalledTimes(12)
  })

  it('maps cached post-connect transport failures, preserves safe API errors, and preserves cancellation', async () => {
    const api = gateway()
    api.search.mockRejectedValue(new Error(`fetch JSON stack ${descriptor.accessToken}`))
    const search = createSearchTool(managerWith(api), config)
    const transport = await search.execute({ query: 'q' }, exec).catch((error: unknown) => error)
    expect(String(transport)).toContain('KG 连接已中断')
    expect(String(transport)).not.toMatch(/fetch|JSON|stack|secret-token/)

    api.search.mockRejectedValue(new KgApiError(422, 'validation_error', '查询参数错误', false, 'req-1', 'api', 'search'))
    await expect(search.execute({ query: 'q' }, exec)).rejects.toMatchObject({ status: 422, code: 'validation_error', requestId: 'req-1' })

    api.search.mockRejectedValue(new KgApiError(422, 'validation_error', `查询参数错误 ${descriptor.accessToken}`, false, `req-${descriptor.accessToken}`, 'api', 'search'))
    const redactedError = await search.execute({ query: 'q' }, exec).catch((error: unknown) => error)
    expect(redactedError).toMatchObject({ status: 422, code: 'validation_error' })
    expect(String(redactedError)).not.toContain(descriptor.accessToken)

    const controller = new AbortController()
    const reason = new Error('caller cancelled')
    controller.abort(reason)
    await expect(search.execute({ query: 'q' }, { ...exec, signal: controller.signal })).rejects.toBe(reason)
  })

  it('maps a post-connect transport failure for every local tool without leaking its token', async () => {
    type Executable = { execute(args: unknown, context: ToolRunContext): Promise<unknown> }
    type Rejectable = { mockRejectedValue(value: unknown): unknown }
    const cases: Array<{ method: keyof KgGateway; build(manager: ConnectionManager, fs: FileSystem): Executable; args: unknown }> = [
      { method: 'listSources', build: manager => createSourceTools(manager, config)[0] as unknown as Executable, args: {} },
      { method: 'createSource', build: manager => createSourceTools(manager, config)[1] as unknown as Executable, args: { name: 'New' } },
      { method: 'search', build: manager => createSearchTool(manager, config) as unknown as Executable, args: { query: 'q' } },
      { method: 'searchPcd', build: manager => createPcdTool(manager, config) as unknown as Executable, args: { source_ids: ['default'] } },
      { method: 'read', build: manager => createReadTool(manager, config) as unknown as Executable, args: { evidence_ref: localRef } },
      { method: 'readImage', build: manager => createImageTool(manager, config, fakeAttachments() as never) as unknown as Executable, args: { image_url: '/api/v1/sources/default/assets/a.assets/images/p1.png' } },
      { method: 'listDocuments', build: manager => createDocumentTools(manager, config)[0] as unknown as Executable, args: {} },
      { method: 'getDocument', build: manager => createDocumentTools(manager, config)[1] as unknown as Executable, args: { document_id: 'doc' } },
      { method: 'reprocessDocument', build: manager => createDocumentTools(manager, config)[2] as unknown as Executable, args: { document_id: 'doc' } },
      { method: 'deleteDocument', build: manager => createDocumentTools(manager, config)[3] as unknown as Executable, args: { document_id: 'doc' } },
      { method: 'uploadFile', build: (manager, fs) => createUploadTool(manager, config, fs) as unknown as Executable, args: { path: '/tmp/a.md' } },
      { method: 'ingestText', build: manager => createIngestTextTool(manager, config) as unknown as Executable, args: { text: 'text' } },
    ]
    for (const item of cases) {
      const api = gateway()
      ;(api[item.method] as unknown as Rejectable).mockRejectedValue(new Error(`fetch JSON stack ${descriptor.accessToken}`))
      const tool = item.build(managerWith(api), fakeFs())
      const error = await tool.execute(item.args, exec).catch((caught: unknown) => caught)
      expect(String(error)).toContain('KG 连接已中断')
      expect(String(error)).not.toMatch(/fetch|JSON|stack|secret-token/)
    }
  })

  it('requires the delete operation to ask through tools/pre-execute', async () => {
    const next = vi.fn().mockResolvedValue({ kind: 'allow' })
    await expect(kgDeleteApprovalGate({ name: 'kg_delete_document' } as never, next)).resolves.toEqual({
      kind: 'ask', reason: 'Deleting a KG document cannot be undone',
    })
    expect(next).not.toHaveBeenCalled()
    await expect(kgDeleteApprovalGate({ name: 'kg_get_document' } as never, next)).resolves.toEqual({ kind: 'allow' })
  })

  it('fails locally before calling endpoints that KG does not advertise', async () => {
    type Executable = { execute(args: unknown, context: ToolRunContext): Promise<unknown> }
    const api = gateway()
    const reduced = managerWith(api, {
      capabilities: { schemaVersion: 1, capabilities: ['knowledge.search'] },
    })
    const rows: Array<{ capability: string; method: keyof KgGateway; tool: Executable; args: unknown }> = [
      { capability: 'knowledge.search.pcd', method: 'searchPcd', tool: createPcdTool(reduced, config) as unknown as Executable, args: { source_ids: ['default'] } },
      { capability: 'sources.list', method: 'listSources', tool: createSourceTools(reduced, config)[0] as unknown as Executable, args: {} },
      { capability: 'sources.create', method: 'createSource', tool: createSourceTools(reduced, config)[1] as unknown as Executable, args: { name: 'New' } },
      { capability: 'knowledge.read', method: 'read', tool: createReadTool(reduced, config) as unknown as Executable, args: { evidence_ref: localRef } },
      { capability: 'knowledge.read', method: 'readImage', tool: createImageTool(reduced, config, fakeAttachments() as never) as unknown as Executable, args: { image_url: '/api/v1/sources/default/assets/a.assets/images/p1.png' } },
      { capability: 'documents.list', method: 'listDocuments', tool: createDocumentTools(reduced, config)[0] as unknown as Executable, args: { source_id: 'default' } },
      { capability: 'documents.get', method: 'getDocument', tool: createDocumentTools(reduced, config)[1] as unknown as Executable, args: { source_id: 'default', document_id: 'doc' } },
      { capability: 'documents.reprocess', method: 'reprocessDocument', tool: createDocumentTools(reduced, config)[2] as unknown as Executable, args: { source_id: 'default', document_id: 'doc' } },
      { capability: 'documents.delete', method: 'deleteDocument', tool: createDocumentTools(reduced, config)[3] as unknown as Executable, args: { source_id: 'default', document_id: 'doc' } },
      { capability: 'documents.upload', method: 'uploadFile', tool: createUploadTool(reduced, config, fakeFs()) as unknown as Executable, args: { source_id: 'default', path: '/tmp/a.md' } },
      { capability: 'documents.ingest', method: 'ingestText', tool: createIngestTextTool(reduced, config) as unknown as Executable, args: { source_id: 'default', text: 'text' } },
    ]
    for (const row of rows) {
      await expect(row.tool.execute(row.args, exec), row.capability).rejects.toThrow(new RegExp(`does not provide ${row.capability}`))
      expect(api[row.method], row.capability).not.toHaveBeenCalled()
    }
    await expect(createSearchTool(reduced, config).execute({ query: 'q' }, exec)).resolves.toBeDefined()
  })

  it('uses explicit source ids for supported document operations without requiring sources.list', async () => {
    type Executable = { execute(args: unknown, context: ToolRunContext): Promise<unknown> }
    const api = gateway()
    const noDefault = { ...descriptor, defaultSourceId: null }
    const cases: Array<{ capability: string; method: keyof KgGateway; tool(manager: ConnectionManager): Executable; args: Record<string, unknown> }> = [
      { capability: 'documents.list', method: 'listDocuments', tool: manager => createDocumentTools(manager, config)[0] as unknown as Executable, args: {} },
      { capability: 'documents.get', method: 'getDocument', tool: manager => createDocumentTools(manager, config)[1] as unknown as Executable, args: { document_id: 'doc-1' } },
      { capability: 'documents.reprocess', method: 'reprocessDocument', tool: manager => createDocumentTools(manager, config)[2] as unknown as Executable, args: { document_id: 'doc-1' } },
      { capability: 'documents.delete', method: 'deleteDocument', tool: manager => createDocumentTools(manager, config)[3] as unknown as Executable, args: { document_id: 'doc-1' } },
      { capability: 'documents.upload', method: 'uploadFile', tool: manager => createUploadTool(manager, config, fakeFs()) as unknown as Executable, args: { path: '/tmp/a.md' } },
      { capability: 'documents.ingest', method: 'ingestText', tool: manager => createIngestTextTool(manager, config) as unknown as Executable, args: { text: 'note' } },
    ]
    for (const item of cases) {
      api.listSources.mockClear()
      ;(api[item.method] as ReturnType<typeof vi.fn>).mockClear()
      const manager = managerWith(api, {
        descriptor: noDefault,
        capabilities: {
          schemaVersion: 1, capabilities: [item.capability], defaultSourceId: null,
          ...(item.capability === 'documents.upload' ? { upload: { maxMb: 8, extensions: ['md'] } } : {}),
        },
      })
      const tool = item.tool(manager)
      await expect(tool.execute({ ...item.args, source_id: 'explicit-source' }, exec), item.capability).resolves.toBeDefined()
      expect(api.listSources, item.capability).not.toHaveBeenCalled()
      expect(api[item.method], item.capability).toHaveBeenCalled()

      ;(api[item.method] as ReturnType<typeof vi.fn>).mockClear()
      await expect(tool.execute(item.args, exec), item.capability).rejects.toThrow(/source_id/)
      expect(api.listSources, item.capability).not.toHaveBeenCalled()
      expect(api[item.method], item.capability).not.toHaveBeenCalled()
    }
  })
})
