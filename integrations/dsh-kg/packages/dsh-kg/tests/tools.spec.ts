import { describe, expect, it } from 'vitest'
import { resolveConfig } from '../src/config.ts'
import { KG_LOCAL_SYSTEM_PROMPT, KG_SYSTEM_PROMPT } from '../src/index.ts'
import { createReadTool } from '../src/tools/read.ts'
import { createSearchTool } from '../src/tools/search.ts'

class FakeClient {
  readonly calls: { method: string; params: Record<string, unknown>; signal?: AbortSignal }[] = []
  async request(method: 'search' | 'read', params: Record<string, unknown>, signal?: AbortSignal) {
    this.calls.push({ method, params, ...(signal ? { signal } : {}) })
    if (method === 'search') {
      return {
        query: '上传限制', evidences: [{
          evidenceRef: 'YWJj', namespaceId: 'product-docs', sourceId: 'manual',
          title: '上传说明', excerpt: '最大 100 MiB', score: 0.91,
        }],
      }
    }
    return { title: '上传说明', content: '甲😀乙', offset: 0, nextOffset: 3, totalChars: 8 }
  }
}

const config = resolveConfig({
  mode: 'embedded',
  pythonCommand: 'python3', envFile: '/config/kg.env',
  namespaces: [{ id: 'product-docs', label: '产品文档' }],
  maxResults: 8, maxReadChars: 20_000,
})

describe('model tools', () => {
  it('kg_search maps defaults, caps and cancellation into one canonical request', async () => {
    const client = new FakeClient()
    const tool = createSearchTool(client as any, config)
    const controller = new AbortController()

    const value = await tool.execute({ query: '上传限制', limit: 50 }, { signal: controller.signal } as any)

    expect(tool.name).toBe('kg_search')
    expect(tool.parameters.properties).toMatchObject({
      mode: { description: expect.stringContaining('fast') },
      limit: { description: expect.stringContaining('8') },
    })
    expect(Object.keys(tool.parameters.properties ?? {})).toEqual(['query', 'namespaces', 'mode', 'limit'])
    expect(tool.parameters.required).toEqual(['query'])
    expect(tool.isConcurrencySafe?.({ query: '上传限制' })).toBe(true)
    expect(client.calls[0]).toEqual({
      method: 'search',
      params: { query: '上传限制', namespaces: ['product-docs'], mode: 'fast', limit: 8 },
      signal: controller.signal,
    })
    expect(value).toMatchObject({ evidences: [{ evidenceRef: 'YWJj' }] })
    expect(tool.output.render({}, value as any)[0]).toMatchObject({ type: 'text' })
    expect((tool.output.render({}, value as any)[0] as any).text).toContain('1. [产品文档] 上传说明')
    expect(tool.presentCall?.({ query: '上传限制' })).toEqual({
      card: 'generic', title: 'Search KG knowledge', kind: 'search', rawInput: '上传限制',
    })
  })

  it('checks embedded engine limits before sending a request and supports smaller explicit scopes', async () => {
    const client = new FakeClient()
    const namespaces = Array.from({ length: 101 }, (_, i) => 'n' + i)
    const tool = createSearchTool(client as any, resolveConfig({
      mode: 'embedded', pythonCommand: 'python3', envFile: '/config/kg.env',
      namespaces: namespaces.map(id => ({ id, label: id })),
    }))
    const exec = { signal: new AbortController().signal } as any
    const query = 'x'.repeat(3999) + '🔧'
    await expect(tool.execute({ query }, exec)).rejects.toThrow(/100 namespaces/)
    await expect(tool.execute({ query: query + 'x', namespaces: ['n0'] }, exec)).rejects.toThrow(/4000 characters/)
    expect(client.calls).toHaveLength(0)
    await tool.execute({ query, namespaces: namespaces.slice(0, 100) }, exec)
    await tool.execute({ query, namespaces: ['n100'] }, exec)
    expect(client.calls[0]!.params).toMatchObject({ query, namespaces: namespaces.slice(0, 100) })
    expect(client.calls[1]!.params.namespaces).toEqual(['n100'])
    const limited = createSearchTool(Object.assign(client, { searchLimits: { queryChars: 10, namespaces: 25 } }) as any, config)
    await expect(limited.execute({ query: 'x'.repeat(11) }, exec)).rejects.toThrow(/10 characters/)
    expect(client.calls).toHaveLength(2)
  })

  it('kg_search rejects a namespace outside the configured allowlist', async () => {
    const tool = createSearchTool(new FakeClient() as any, config)
    await expect(tool.execute({ query: 'q', namespaces: ['private'] }, { signal: new AbortController().signal } as any))
      .rejects.toThrow(/configured/)
  })

  it('kg_read shows an optional continuation with the exact next offset', async () => {
    const client = new FakeClient()
    const tool = createReadTool(client as any, config)
    const value = await tool.execute({ evidence_ref: 'YWJj' }, { signal: new AbortController().signal } as any)
    const text = (tool.output.render({}, value as any)[0] as any).text

    expect(tool.name).toBe('kg_read')
    expect(tool.parameters.properties).toMatchObject({
      max_chars: { description: expect.stringContaining(String(config.maxReadChars)) },
    })
    expect(Object.keys(tool.parameters.properties ?? {})).toEqual(['evidence_ref', 'offset', 'max_chars', 'include_events'])
    expect(client.calls[0]?.params).toEqual({ evidenceRef: 'YWJj', offset: 0, maxChars: 20_000, includeEvents: false })
    expect(text).toContain('甲😀乙')
    expect(text).toContain('If more text is needed, use kg_read')
    expect(text).toContain('offset=3')
    expect(tool.presentCall?.({ evidence_ref: 'YWJj' })).toEqual({
      card: 'generic', title: 'Read KG evidence', kind: 'read', rawInput: 'YWJj',
    })
  })

  it('distinguishes searching across chunks from reading one hit in both modes', () => {
    for (const prompt of [KG_SYSTEM_PROMPT, KG_LOCAL_SYSTEM_PROMPT]) {
      expect(prompt).toContain('kg_search')
      expect(prompt).toContain('kg_read')
      expect(prompt).toContain('evidence_ref')
      expect(prompt).toContain('cannot read adjacent chunks')
    }
    expect(KG_LOCAL_SYSTEM_PROMPT).toContain('strategy="vector"')
    expect(KG_SYSTEM_PROMPT).not.toContain('strategy=')
  })
})
