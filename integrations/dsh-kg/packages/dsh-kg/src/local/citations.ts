import type { Context } from '@deepseek-ai/cordis'
import { writeFileAtomic } from '@deepseek-ai/dsh-atomic-write'
import type {} from '@deepseek-ai/dsh-client-connection'
import { dshCachePath, dshPath } from '@deepseek-ai/dsh-home-paths'
import { createHmac } from 'node:crypto'
import { readFile } from 'node:fs/promises'
import { join } from 'node:path'
import type { KgConnectionManager } from '../connection/manager.js'
import type { KgConnectionDescriptor } from '../connection/types.js'
import { connectLocal, type ConnectionManager, type LocalConnection } from '../tools/local.js'
import { KgApiError, type KgCitation } from './api-client.js'
import { AnswerFigures, type FigureHit } from './answer-figures.js'
import { linkCitations } from './citation-links.js'
import type { KgGateway } from './gateway.js'
import { materializePreview, PreviewFailure, prunePreviews } from './preview.js'

const CAPABILITY = 'knowledge.citation_preview'
const PCD_CAPABILITY = 'knowledge.citation_preview.pcd'
const ROUTE = '/api/aim-kg/citation'

export interface CitationTarget extends KgCitation {
  sourceId: string
  chunkId?: string
  /** For an exact row the publication revision is its immutable index ID. */
  pcdRow?: number
}

interface Hit extends FigureHit {
  chunkId?: string
  citation?: KgCitation & { pcdRow?: number }
}

export interface CitationFields {
  filename?: string
  citationHref?: string
  figureMarkdown?: string[]
}

export type LinkCitation = (connection: LocalConnection, sessionId: string | undefined, hit: Hit, callId?: string) => Promise<CitationFields>

function sign(descriptor: KgConnectionDescriptor, sessionId: string, record: string): string {
  // The record is a locator, never authorization. A different session or connector
  // cannot reuse a copied link or substitute another document in its state file.
  return createHmac('sha256', descriptor.accessToken)
    .update(JSON.stringify([descriptor.apiUrl, sessionId, record])).digest('base64url').slice(0, 22)
}

function reply(status: number, value: unknown): Response {
  return Response.json(value, { status, headers: { 'Cache-Control': 'private, no-store' } })
}

/** Durable locators are tiny. Document bytes only enter the expendable cache on click. */
export class CitationPreviews {
  private readonly pending = new Map<string, Promise<unknown>>()
  private readonly images = new Map<string, string>()
  private lastPrune = 0

  constructor(
    private readonly manager: ConnectionManager,
    private readonly records = dshPath('state', 'dsh-kg', 'citations'),
    private readonly cache = dshCachePath('dsh-kg', 'previews'),
  ) {}

  readonly link: LinkCitation = async (connection, sessionId, hit) => {
    if (!hit.citation || !hit.sourceId || !sessionId || !connection.capabilities.capabilities.includes(CAPABILITY)) return {}
    if (hit.citation.pcdRow && !connection.capabilities.capabilities.includes(PCD_CAPABILITY)) return {}
    const target: CitationTarget = { ...hit.citation, sourceId: hit.sourceId, ...(hit.chunkId ? { chunkId: hit.chunkId } : {}) }
    const record = JSON.stringify(target)
    const ref = `c_${sign(connection.descriptor, sessionId, record)}`
    try {
      await writeFileAtomic(join(this.records, `${ref}.json`), record, { mode: 0o600, dirMode: 0o700 })
      return { filename: target.filename, citationHref: `./.aim-citations/${ref}.aimref` }
    } catch {
      // Read-only or full state directories must not turn a search into a failure.
      return { filename: target.filename }
    }
  }

  readonly fetch = async (request: Request): Promise<Response> => {
    const query = new URL(request.url).searchParams
    const ref = query.get('ref')
    const sessionId = query.get('sessionId')
    const view = query.get('view') ?? 'markdown'
    if (!ref || !/^c_[\w-]{22}$/u.test(ref) || !sessionId || sessionId.length > 256
      || (view !== 'markdown' && view !== 'source' && view !== 'original' && view !== 'pdf' && view !== 'formula')) {
      return reply(400, { message: '引用地址无效。' })
    }
    try {
      const record = await readFile(join(this.records, `${ref}.json`), 'utf8').catch(() => undefined)
      if (!record) return reply(404, { message: '引用记录不存在，请重新检索。' })
      const connection = await connectLocal(this.manager, request.signal)
      if (!connection.capabilities.capabilities.includes(CAPABILITY)
        || ref !== `c_${sign(connection.descriptor, sessionId, record)}`) {
        return reply(403, { message: '此引用不属于当前会话或知识库连接。' })
      }
      const target = JSON.parse(record) as CitationTarget
      if (target.pcdRow) {
        const available = connection.capabilities.capabilities
        if (!available.includes(PCD_CAPABILITY) || !available.includes('knowledge.search.pcd')) {
          return reply(403, { message: '当前连接无法查看此工况。' })
        }
        if (view !== 'markdown') return reply(400, { message: '此引用仅提供工况原页。' })
      }
      if (view === 'formula') {
        const index = Number(query.get('index'))
        if (!target.chunkId || !Number.isSafeInteger(index) || index < 1) return reply(400, { message: '公式序号无效。' })
        if (!connection.capabilities.capabilities.includes('knowledge.read')) return reply(403, { message: '暂无读取权限。' })
        if (!connection.capabilities.capabilities.includes('knowledge.read.formula')) return reply(404, { message: '请升级知识库以查看公式原图。' })
        const image = await connection.gateway.readFormula({
          sourceId: target.sourceId, chunkId: target.chunkId, revision: target.revision, index, maxBytes: 10 * 1024 * 1024,
        }, AbortSignal.any([request.signal, AbortSignal.timeout(30_000)]))
        return new Response(new Uint8Array(image.data), { headers: {
          'Content-Type': image.mediaType, 'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff',
        } })
      }
      const key = `${ref}/${view}`
      let flight = this.pending.get(key)
      if (!flight) {
        const directory = sign(connection.descriptor, sessionId, JSON.stringify([target.documentId, target.revision]))
        flight = materializePreview(connection, target, view, join(this.cache, directory), AbortSignal.timeout(60_000), this.images)
          .finally(() => this.pending.delete(key))
        this.pending.set(key, flight)
        if (Date.now() - this.lastPrune > 3_600_000) {
          this.lastPrune = Date.now()
          void flight.then(() => prunePreviews(this.cache, directory)).catch(() => {})
        }
      }
      return reply(200, await flight)
    } catch (error) {
      if (error instanceof KgApiError && view === 'formula') return reply(error.status, { message: '公式原图不可用。' })
      if (error instanceof PreviewFailure) return reply(error.status, { message: error.message })
      return reply(502, { message: '无法加载原文，请检查知识库连接并重试。' })
    }
  }
}

/** Inline figures can be materialized long after the search, even after a port was reused. */
export function figureReader(manager: Pick<KgConnectionManager, 'current' | 'ensureConnected'>, sessionId: string) {
  const current = manager.current
  if (!current?.descriptor || !current.gateway) return
  const owner = sign(current.descriptor, sessionId, 'figures')
  if (!current.discovery?.editionFeatures) return { owner, gateway: current.gateway }
  const readImage: KgGateway['readImage'] = async (request, signal) => {
    const live = await connectLocal(manager, signal)
    if (sign(live.descriptor, sessionId, 'figures') !== owner) throw new Error('KG connection changed')
    return live.gateway.readImage(request, signal)
  }
  return { owner, gateway: { readImage } }
}

/** The shared exact Fetch route is owner-authenticated on both Desktop and Web.
 * Keep the CLI and headless tools independent of the optional client transport. */
export function registerCitations(ctx: Context, manager: KgConnectionManager): LinkCitation {
  const previews = new CitationPreviews(manager)
  const figures = new AnswerFigures(ctx.attachments, sessionId => figureReader(manager, sessionId))
  let active = false
  ctx.inject(['connection'], scope => {
    if (!scope.connection.fetch?.register) return
    scope.connection.fetch.register({ path: ROUTE, methods: ['GET'], requestBody: 'buffered', fetch: previews.fetch })
    scope.on('llm/stream', (options, next) => linkCitations(options, next, figures))
    active = true
    scope.effect(() => () => { active = false })
  })
  return async (connection, sessionId, hit, callId) => {
    if (!active) return {}
    const fields = await previews.link(connection, sessionId, hit)
    if (sessionId && callId && fields.citationHref) {
      try {
        const owner = sign(connection.descriptor, sessionId, 'figures')
        const markdown = figures.remember(connection.descriptor.apiUrl, owner, callId, fields.citationHref, hit)
        if (markdown.length) return { ...fields, figureMarkdown: markdown }
      } catch {
        // Malformed Markdown must not prevent the user from opening the citation.
      }
    }
    return fields
  }
}
