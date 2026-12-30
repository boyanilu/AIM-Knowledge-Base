import { mkdtemp, readFile, readdir, rm, stat, utimes, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { basename, dirname, join } from 'node:path'
import { validateJsonSchemaValue, type ToolExecutionSuccess, type ToolRunContext } from '@deepseek-ai/dsh-tools'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { resolveConfig } from '../src/config.ts'
import { decodeLocalEvidenceRef, KgApiClient, readBounded } from '../src/local/api-client.ts'
import { CitationPreviews, figureReader } from '../src/local/citations.ts'
import { createKgGateway } from '../src/local/gateway.ts'
import { prunePreviews } from '../src/local/preview.ts'
import { createReadTool } from '../src/tools/read.ts'
import { createPcdTool } from '../src/tools/pcd.ts'
import { createSearchTool } from '../src/tools/search.ts'

const apiUrl = 'http://127.0.0.1:8000/api/v1'
const revision = 'a'.repeat(64)
const citation = { document_id: 'doc', filename: '课本.pdf', revision }
const hit = { sourceId: 'kb', chunkId: 'ch', citation: { documentId: 'doc', filename: citation.filename, revision } }
const chunk = { source_id: 'kb', chunk_id: 'ch', content: '正文摘录', heading: '标题', citation }
const markdown = '# 课本\n\n## 标题\n正文摘录\n\n## 后文'
const preview = {
  ...citation, markdown, has_pdf: true, image_publication: 'pub',
  location: { match: 'exact', start_line: 3, end_line: 4, heading: '标题' },
}
const asset = '/api/v1/sources/kb/assets/a.assets/images/p.png?publication=pub'
const sessionId = 'session-1'
const exec = { agent: { id: sessionId }, callId: 'call', signal: new AbortController().signal } as unknown as ToolRunContext
const config = resolveConfig({ mode: 'local' })
type Value = ToolExecutionSuccess['value']

let root: string
beforeEach(async () => { root = await mkdtemp(join(tmpdir(), 'aim-citations-')) })
afterEach(async () => {
  vi.unstubAllGlobals()
  await rm(root, { recursive: true, force: true })
})

function setup() {
  const descriptor = { schemaVersion: 1 as const, name: 'KG', apiUrl, mcpUrl: 'http://127.0.0.1:8000/mcp/', accessToken: 'connector-secret' }
  const http = vi.fn<typeof fetch>(async () => Response.json(preview))
  vi.stubGlobal('fetch', http)
  const connection = {
    descriptor, sourceCount: 1, gateway: createKgGateway(new KgApiClient(descriptor)),
    capabilities: { schemaVersion: 1 as const, capabilities: ['knowledge.search', 'knowledge.read', 'knowledge.read.formula', 'knowledge.citation_preview'] },
  }
  const manager = { ensureConnected: async () => ({ ...connection, status: 'ready' as const, health: true, ready: true }) }
  const index = join(root, 'index')
  const cache = join(root, 'cache')
  const restart = () => new CitationPreviews(manager, index, cache)
  const host = restart()
  return { http, manager, connection, host, restart, index, cache }
}

function request(href: string, view = 'markdown', session = sessionId) {
  const ref = basename(href, '.aimref')
  return new Request(`http://localhost/api/aim-kg/citation?sessionId=${session}&ref=${ref}&view=${view}`)
}

describe('local KG citations', () => {
  it('links each file or distinct value to one matching row and never promotes nested links', async () => {
    const { http, manager, host, connection } = setup()
    if (config.mode !== 'local') throw new Error('Expected local mode')
    connection.capabilities.capabilities.push('knowledge.search.pcd', 'knowledge.citation_preview.pcd')
    const tool = createPcdTool(manager, config, host.link)
    const args = { source_ids: ['kb'] }
    const origin = {
      source_id: 'kb', document_id: 'doc', index_id: 'original-index', code: 'PCD-T1-B', filename: 'test.pdf',
      page: 1, simulated: false, raw: 'raw OCR', citation_href: 'untrusted',
    }
    const page = { document_count: 1, row_count: 2, indexed_documents: 1, incomplete_documents: 0, issues: [], next_offset: null, result_count: 1 }
    http.mockResolvedValueOnce(Response.json({
      ...page, group_by: 'document', hits: [{ ...origin, rows: [{ row_no: 4, outside_range: false }, { row_no: 6, outside_range: false, citation_href: 'untrusted' }] }],
    }))
    const files = await tool.execute(args, exec)
    expect(validateJsonSchemaValue(tool.output.schema, files)).toEqual([])
    expect(files).toMatchObject({ hits: [{ row_no: 4, row_numbers: [4, 6], citation_href: expect.stringMatching(/aimref$/u) }] })
    expect(JSON.stringify(files)).not.toMatch(/original-index|raw OCR|untrusted/u)
    const parameters = { ...args, group_by: 'device' as const }
    http.mockResolvedValueOnce(Response.json({
      ...page, group_by: 'device', hits: [{ ...origin, row_no: 6, value: '007', document_count: 1, row_count: 2 }],
    }))
    const values = await tool.execute(parameters, exec)
    expect(values).toMatchObject({ hits: [{ value: '007', row_no: 6, citation_href: expect.stringMatching(/aimref$/u) }] })
    const rendered = JSON.stringify(tool.output.render(parameters, values as Value))
    expect(rendered).toContain('共 1 个不同取值')
    expect(rendered).not.toContain('row_no')
  })

  it('issues distinct signed PCD row links, rechecks access and opens only that highlighted page', async () => {
    const { http, manager, host, connection, restart } = setup()
    if (config.mode !== 'local') throw new Error('Expected local mode')
    connection.capabilities.capabilities.push('knowledge.search.pcd', 'knowledge.citation_preview.pcd')
    const tool = createPcdTool(manager, config, host.link)
    const args = { source_ids: ['kb'], device: 'R-020-L01', group_by: 'row' as const }
    const response = () => Response.json({
      group_by: 'row', result_count: 12,
      document_count: 2, row_count: 12, indexed_documents: 2, incomplete_documents: 0, issues: [], next_offset: 2,
      hits: [2, 3].map(row_no => ({
        source_id: 'kb', document_id: 'doc', index_id: 'original-index', code: 'PCD-T1-B', filename: 'test.pdf',
        row_no, page: 1, simulated: false, raw: 'raw OCR', bbox: [0, 0, 1, 1], citation_href: 'untrusted',
      })),
    })
    http.mockResolvedValueOnce(response())
    const value = await tool.execute(args, exec)
    expect(validateJsonSchemaValue(tool.output.schema, value)).toEqual([])
    const rendered = JSON.stringify(tool.output.render(args, value as Value))
    expect(rendered).toContain('共命中 2 份文件、12 行工况。本页显示 2 行。')
    expect(rendered).not.toMatch(/original-index|raw OCR|bbox|connector-secret|untrusted/u)
    const { hits: [first, second] } = value as { hits: [{ citation_href: string }, { citation_href: string }] }
    expect(first.citation_href).toMatch(/^\.\/\.aim-citations\/c_[\w-]{22}\.aimref$/u)
    expect(second.citation_href).not.toEqual(first.citation_href)
    expect(rendered).toContain(second.citation_href)
    const fresh = restart()
    expect((await fresh.fetch(request(first.citation_href, 'markdown', 'other'))).status).toBe(403)
    expect((await fresh.fetch(request(first.citation_href, 'pdf'))).status).toBe(400)
    expect(http).toHaveBeenCalledOnce()
    const png = Buffer.from('89504e470d0a1a0a', 'hex')
    http.mockResolvedValueOnce(new Response(png, { headers: { 'content-type': 'image/png' } }))
    const opened = await fresh.fetch(request(second.citation_href))
    const { path } = await opened.json() as { path: string }
    expect(http).toHaveBeenLastCalledWith(new URL(apiUrl + '/manufacturing/pcd/kb/original-index/rows/3/preview'),
      expect.objectContaining({ redirect: 'error', headers: { Authorization: 'Bearer connector-secret' } }))
    expect(basename(path)).toBe('test-p1-row3.png')
    expect(await readFile(path)).toEqual(png)
    http.mockResolvedValueOnce(new Response(null, { status: 404 }))
    expect((await fresh.fetch(request(second.citation_href))).status).toBe(404)
    connection.capabilities.capabilities.pop()
    expect((await fresh.fetch(request(first.citation_href))).status).toBe(403)
    http.mockResolvedValueOnce(response())
    expect(JSON.stringify(await tool.execute(args, exec))).not.toContain('citation_href')
  })

  it('revalidates edition identity before materializing a figure from an earlier search', async () => {
    const { connection, manager, http } = setup()
    const old = await manager.ensureConnected()
    const replacement = { ...connection.descriptor, accessToken: 'rotated-test-value' }
    const current = { ...old, discovery: { source: 'file' as const, descriptor: old.descriptor, diagnostics: [], editionFeatures: [] } }
    const verify = vi.fn().mockResolvedValue({ ...old, descriptor: replacement })
    const reader = figureReader({ current, ensureConnected: verify }, sessionId)!
    await expect(reader.gateway.readImage({ imageUrl: asset, maxBytes: 1024 }, exec.signal)).rejects.toThrow('connection changed')
    expect(verify).toHaveBeenCalledOnce()
    expect(http).not.toHaveBeenCalled()
  })

  it('keeps formula crops out of Markdown and fetches one from a signed, revision-bound click', async () => {
    const { host, http, connection } = setup()
    const { citationHref } = await host.link(connection, sessionId, hit)
    http.mockResolvedValueOnce(Response.json({ ...preview, formula_labels: ['x', 'y'] }))
    const opened = await host.fetch(request(citationHref!))
    const result = await opened.json() as { path: string; formulaLabels: string[] }
    expect(result.formulaLabels).toEqual(['x', 'y'])
    expect(await readFile(result.path, 'utf8')).toBe(markdown)
    expect((await host.fetch(request(citationHref!, 'formula&index=2', 'other'))).status).toBe(403)
    expect((await host.fetch(request(citationHref!, 'formula&index=0'))).status).toBe(400)
    expect(http).toHaveBeenCalledOnce()
    http.mockResolvedValueOnce(new Response('crop', { headers: { 'content-type': 'image/jpeg' } }))
    const crop = await host.fetch(request(citationHref!, 'formula&index=2'))
    expect(await crop.text()).toBe('crop')
    expect(crop.headers.get('cache-control')).toContain('no-store')
    expect(http).toHaveBeenLastCalledWith(
      apiUrl + '/sources/kb/chunks/ch/formula-image?index=2&revision=' + revision,
      expect.objectContaining({ redirect: 'error', headers: { Authorization: 'Bearer connector-secret' } }),
    )
    http.mockResolvedValueOnce(new Response(null, { status: 409 }))
    expect((await host.fetch(request(citationHref!, 'formula&index=2'))).status).toBe(409)
  })

  it('publishes matching search and read links without downloading the document or leaking credentials', async () => {
    const { host, http, manager, index, cache, connection } = setup()
    http.mockResolvedValueOnce(Response.json({
      query: '课本', stats: {}, sections: [{ ...chunk, content: chunk.content + ' $$x$$', rank: 1, score: 0.9 }],
      images: [
        { id: 'image', document_id: 'doc', source_id: 'kb', image_url: asset, chunk_id: 'ch', context_status: 'ambiguous', citation },
        { id: 'located', document_id: 'doc', source_id: 'kb', image_url: asset, chunk_id: 'ch', context_status: 'chunk', citation },
        { id: 'unrelated', document_id: 'different', source_id: 'kb', image_url: asset, citation },
      ],
    })).mockResolvedValueOnce(Response.json({ ...chunk, content: chunk.content + '\n\n![](' + asset + ')' }))
    const search = createSearchTool(manager, config, host.link)
    const args = { query: '课本' }
    const result = await search.execute(args, exec)
    expect(validateJsonSchemaValue(search.output.schema, result)).toEqual([])
    const { evidences: [evidence], images: [image, located, unrelated] } = result as {
      evidences: [{ citationHref: string; evidenceRef: string }]; images: [{ citationHref: string }, { citationHref: string }, object]
    }
    expect(evidence.citationHref).toMatch(/^\.\/\.aim-citations\/c_[\w-]{22}\.aimref$/)
    expect(decodeLocalEvidenceRef(evidence.evidenceRef).revision).toBe(revision)
    expect(image.citationHref).toBeTruthy()
    expect(image.citationHref).not.toEqual(evidence.citationHref)
    expect(image).not.toHaveProperty('chunkId')
    expect(located).toMatchObject({ citationHref: evidence.citationHref, chunkId: 'ch' })
    expect(unrelated).not.toHaveProperty('citationHref')
    const citePage = vi.fn(host.link)
    const read = createReadTool(manager, config, citePage)
    const input = { evidence_ref: evidence.evidenceRef, max_chars: chunk.content.length }
    const page = await read.execute(input, exec)
    // The unseen image on the next page must never be eligible for this answer.
    expect(citePage).toHaveBeenCalledWith(expect.anything(), sessionId, expect.objectContaining({ content: chunk.content }), exec.callId)
    expect(validateJsonSchemaValue(read.output.schema, page)).toEqual([])
    expect(page).toMatchObject({ citationHref: evidence.citationHref, filename: citation.filename, content: chunk.content })
    for (const rendered of [search.output.render(args, result as Value), read.output.render(input, page as Value)]) {
      expect(rendered[0]).toMatchObject({ text: expect.stringContaining(`citation_href: ${evidence.citationHref}`) })
      expect(JSON.stringify(rendered)).not.toContain('connector-secret')
    }
    expect(http).toHaveBeenCalledTimes(2)
    expect(await readdir(index)).toHaveLength(2)
    const record = await readFile(join(index, basename(evidence.citationHref, '.aimref') + '.json'), 'utf8')
    expect(JSON.parse(record)).toEqual({ ...hit.citation, sourceId: 'kb', chunkId: 'ch' })
    await expect(stat(cache)).rejects.toMatchObject({ code: 'ENOENT' })
    expect((await host.fetch(request(image.citationHref))).ok).toBe(true)
    expect(String(http.mock.lastCall?.[0])).toContain('/sources/kb/documents/doc/citation-preview?')
    expect((await host.fetch(request(located.citationHref))).ok).toBe(true)
    expect(String(http.mock.lastCall?.[0])).toContain(`/sources/kb/chunks/ch/preview?revision=${revision}`)
    expect(await host.link(connection, undefined, hit)).toEqual({})
    connection.capabilities.capabilities.pop()
    expect(await host.link(connection, sessionId, hit)).toEqual({})
  })

  it('restores a citation after restart, rechecks access on every click, and refuses a substituted target', async () => {
    const { host, http, connection, restart, index } = setup()
    const { citationHref: href } = await host.link(connection, sessionId, hit)
    const fresh = restart()
    const response = await fresh.fetch(request(href!))
    expect(response.headers.get('Cache-Control')).toContain('no-store')
    const opened = await response.json() as { path: string }
    expect(opened).toMatchObject({ hasPdf: true, location: { match: 'exact', startLine: 3, endLine: 4, heading: '标题' } })
    expect(await readFile(opened.path, 'utf8')).toBe(markdown)
    expect((await stat(opened.path)).mode & 0o222).toBe(0)
    expect(String(http.mock.calls[0]![0])).toBe(`${apiUrl}/sources/kb/chunks/ch/preview?revision=${revision}&view=markdown`)
    expect(http.mock.calls[0]![1]).toMatchObject({ redirect: 'error', headers: { Authorization: 'Bearer connector-secret' } })
    http.mockResolvedValueOnce(new Response('connector-secret', { status: 403 }))
    const revoked = await fresh.fetch(request(href!))
    expect(revoked.status).toBe(403)
    expect(await revoked.text()).not.toContain('connector-secret')
    expect((await fresh.fetch(request(href!, 'markdown', 'another-session'))).status).toBe(403)
    expect((await fresh.fetch(request(href!, 'edit'))).status).toBe(400)
    expect((await fresh.fetch(request('malformed'))).status).toBe(400)
    connection.descriptor.accessToken = 'rotated'
    expect((await fresh.fetch(request(href!))).status).toBe(403)
    connection.descriptor.accessToken = 'connector-secret'
    await writeFile(join(index, basename(href!, '.aimref') + '.json'), '{"documentId":"forged"}')
    expect((await fresh.fetch(request(href!))).status).toBe(403)
    expect(http).toHaveBeenCalledTimes(2)
  })

  it('keeps line numbers, limits image downloads to the publication, and leaves source and upload text intact', async () => {
    const { host, http, connection } = setup()
    const { citationHref: href } = await host.link(connection, sessionId, hit)
    const body = [
      `![图](${asset})`, '![外部](https://example.com/track.png)', `![跨库](${asset.replace('/kb/', '/other/')})`,
      `![旧图](${asset.replace('=pub', '=old')})`, '```md', '![代码](file:///private)', '```',
    ].join('\n')
    http.mockResolvedValueOnce(Response.json({ ...preview, markdown: body }))
      .mockResolvedValueOnce(new Response(new Uint8Array([137, 80, 78, 71]), { headers: { 'Content-Type': 'image/png' } }))
    const { path } = await (await host.fetch(request(href!))).json() as { path: string }
    const rendered = await readFile(path, 'utf8')
    expect(rendered.split('\n')).toHaveLength(body.split('\n').length)
    expect(rendered).toMatch(/^!\[图\]\(\.\/images\/[a-f0-9]{64}\.png\)\n外部\n跨库\n旧图\n/)
    expect(rendered).toContain('![代码](file:///private)')
    expect(await readdir(join(dirname(path), 'images'))).toHaveLength(1)
    expect(http).toHaveBeenCalledTimes(2)
    for (const view of ['source', 'original']) {
      http.mockResolvedValueOnce(Response.json({ ...preview, markdown: body }))
      const text = await (await host.fetch(request(href!, view))).json() as { path: string }
      expect(text.path).toMatch(/\.txt$/)
      expect(await readFile(text.path, 'utf8')).toBe(body)
    }
    expect(http).toHaveBeenCalledTimes(4)
  })

  it('requires a matching publication and valid PDF, including on a repeated open', async () => {
    const { host, http, connection } = setup()
    const { citationHref: href } = await host.link(connection, sessionId, hit)
    const pdf = (bytes: string) => new Response(bytes, { headers: { 'Content-Type': 'application/pdf' } })
    http.mockResolvedValueOnce(Response.json({ ...preview, revision: 'b'.repeat(64) }))
      .mockResolvedValueOnce(pdf('<html>'))
      .mockResolvedValueOnce(pdf('%PDF-1.7\n'))
      .mockResolvedValueOnce(new Response(null, { status: 409 }))
    expect((await host.fetch(request(href!))).status).toBe(409)
    expect((await host.fetch(request(href!, 'pdf'))).status).toBe(415)
    const { path } = await (await host.fetch(request(href!, 'pdf'))).json() as { path: string }
    expect(basename(path)).toBe(citation.filename)
    expect(await readFile(path, 'utf8')).toBe('%PDF-1.7\n')
    expect((await host.fetch(request(href!, 'pdf'))).status).toBe(404)
    await expect(readBounded(new Response('abcdefgh'), 4)).rejects.toMatchObject({ status: 413 })
  })

  it('recovers missing illustrations, shares a document across positions and can rebuild an expired cache', async () => {
    const { host, http, connection, cache } = setup()
    const first = await host.link(connection, sessionId, hit)
    const second = await host.link(connection, sessionId, { ...hit, chunkId: 'next' })
    const body = { ...preview, markdown: markdown + `\n![图](${asset})` }
    const another = { ...body, location: { match: 'heading', start_line: 6, heading: '后文' } }
    http.mockResolvedValueOnce(Response.json(body))
      .mockResolvedValueOnce(new Response(null, { status: 404 }))
      .mockResolvedValueOnce(Response.json(another))
      .mockResolvedValueOnce(new Response('png', { headers: { 'Content-Type': 'image/png' } }))
      .mockResolvedValueOnce(Response.json(body))
    const open = async (href: string) => {
      const response = await host.fetch(request(href))
      expect(response.status).toBe(200)
      return await response.json() as { path: string; location: { startLine: number } }
    }
    const page = await open(first.citationHref!)
    expect(await readFile(page.path, 'utf8')).toBe(markdown + '\n图')
    const next = await open(second.citationHref!)
    expect(next).toMatchObject({ path: page.path, location: { startLine: 6 } })
    expect(await readFile(next.path, 'utf8')).toContain('![图](./images/')
    expect(await open(first.citationHref!)).toMatchObject({ path: page.path, location: { startLine: 3 } })
    expect(http).toHaveBeenCalledTimes(5)
    await utimes(dirname(page.path), 0, 0)
    await prunePreviews(cache, '')
    await expect(stat(page.path)).rejects.toMatchObject({ code: 'ENOENT' })
    expect((await open(first.citationHref!)).path).toBe(page.path)
  })
})
