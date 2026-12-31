import type { KgCapabilityDescriptor, KgConnectionDescriptor } from '../connection/types.js'
import { checkedPcdResponse, type PcdRequest, type PcdResponse } from './pcd.js'

/** One KG source projected through its public REST fields. */
export interface KgSource {
  readonly id: string
  readonly name: string
  readonly description?: string
  readonly status?: string
  readonly documentCount?: number
  readonly chunkCount?: number
  readonly [field: string]: unknown
}

/** Parameters accepted by KG's source creation endpoint. */
export interface CreateSourceRequest {
  readonly name: string
  readonly description?: string
  readonly connectorKind?: string
  readonly config?: Readonly<Record<string, unknown>>
}

/** Parameters for structured workspace search. */
export interface KgSearchRequest {
  readonly query: string
  /** Present only for one image selected from the current DSH user message. */
  readonly image?: Pick<KgDownloadedImage, 'data' | 'mediaType'>
  readonly sourceIds?: readonly string[]
  readonly topK?: number
  readonly strategy?: string
}

/** Public identity of the exact publication searched. Optional on older KG servers. */
export interface KgCitation {
  readonly documentId: string
  readonly filename: string
  readonly revision: string
}

function citationFields(value: unknown): { citation?: KgCitation } {
  if (!value || typeof value !== 'object') return {}
  const { document_id, filename, revision } = value as Record<string, unknown>
  if (typeof document_id !== 'string' || !document_id || typeof filename !== 'string' || !filename
    || typeof revision !== 'string' || !/^[a-f0-9]{64}$/u.test(revision)) return {}
  return { citation: { documentId: document_id, filename, revision } }
}

/** One structured evidence section returned by KG. */
export interface KgSearchSection {
  readonly citation?: KgCitation
  readonly sourceId: string
  readonly sourceName: string | null
  readonly chunkId: string
  readonly heading: string
  readonly content: string
  readonly score: number
  readonly rank: number
}

/** One image hit returned by KG's multimodal channel. */
export interface KgImageHit {
  readonly citation?: KgCitation
  readonly chunkId?: string
  readonly matchKind?: string
  readonly contextStatus?: string
  readonly reason?: string
  readonly id: string
  readonly sourceId: string
  readonly sourceName: string | null
  readonly documentId: string
  readonly imageUrl: string
  readonly caption: string
  readonly heading: string
  readonly score: number
}

export interface KgDownloadedImage {
  readonly imageUrl: string
  readonly sourceId: string
  readonly name: string
  readonly mediaType: 'image/png' | 'image/jpeg' | 'image/webp' | 'image/gif'
  readonly data: Uint8Array
}

/** Structured search response used by the local gateway. */
export interface KgSearchResult {
  readonly query: string
  readonly sections: readonly KgSearchSection[]
  readonly images: readonly KgImageHit[]
  readonly summary: string
  readonly stats: Readonly<Record<string, unknown>>
}

/** Bytes already admitted by dsh FS for one multipart upload. */
export interface KgFileUpload {
  readonly sourceId: string
  readonly filename: string
  readonly contentType: string
  readonly bytes: Uint8Array
}

/** Text content to ingest into one source. */
export interface KgTextIngest {
  readonly sourceId: string
  readonly text: string
  readonly title?: string
  readonly messages?: readonly Readonly<Record<string, unknown>>[]
}

/** A source-bound KG document or processing job. */
export interface KgDocument {
  readonly id: string
  readonly sourceId?: string
  readonly filename?: string
  readonly status?: 'pending' | 'loading' | 'extracting' | 'pausing' | 'paused' | 'deleting' | 'delete_failed' | 'ready' | 'failed'
  readonly progress?: number
  readonly chunkCount?: number
  readonly error?: string | null
  readonly errorLayer?: string | null
  readonly errorStage?: string | null
  readonly [field: string]: unknown
}

/** One asynchronous KG processing job returned by document mutations. */
export interface KgJob {
  readonly id: string
  readonly status: 'queued' | 'running' | 'paused' | 'succeeded' | 'failed'
  readonly sourceId: string | null
  readonly documentId: string | null
  readonly type: 'process_document' | 'reprocess_document' | 'delete_document' | 'sync_source' | 'index_universe' | 'octx_preflight' | 'octx_import' | 'octx_export' | 'octx_gc_installation' | 'octx_gc_transfer'
  readonly progress?: number
  readonly attempts?: number
  readonly error?: string | null
}

/** Reprocess endpoint job with its operation-specific type. */
export interface KgReprocessJob extends KgJob {
  readonly type: 'process_document'
}

/** Delete endpoint job with its operation-specific type. */
export interface KgDeleteJob extends KgJob {
  readonly type: 'delete_document'
}

/** Full content for one source chunk. */
export interface KgChunk {
  readonly citation?: KgCitation
  readonly sourceId: string
  readonly chunkId: string
  readonly content: string
  readonly [field: string]: unknown
}

/** Versioned local reference emitted by search and accepted by read. */
export interface LocalEvidenceRef {
  readonly v: 1
  readonly sourceId: string
  readonly chunkId: string
  readonly revision?: string
}

export interface FormulaRequest {
  readonly sourceId: string
  readonly chunkId: string
  readonly index: number
  readonly revision?: string
  readonly maxBytes: number
}

interface KgErrorPayload {
  readonly code: string
  readonly message: string
  readonly retryable?: boolean
  readonly request_id?: string
  readonly layer?: string
  readonly stage?: string
}

/** A non-success KG response with its stable public error fields. */
export class KgApiError extends Error {
  /**
   * @param status - HTTP status returned by KG.
   * @param code - stable KG error code.
   * @param message - redacted public error message.
   * @param retryable - whether KG considers a retry safe.
   * @param requestId - optional KG request identifier.
   * @param layer - public KG responsibility category.
   * @param stage - public KG processing stage.
   */
  constructor(
    readonly status: number,
    readonly code: string,
    message: string,
    readonly retryable: boolean | undefined,
    readonly requestId: string | undefined,
    readonly layer: string | undefined,
    readonly stage: string | undefined,
  ) {
    super(`KG API ${status} ${code}: ${message}`)
    this.name = 'KgApiError'
  }
}

function object(value: unknown, label: string): Record<string, unknown> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) throw new Error(`dsh-kg: ${label} must be an object`)
  return value as Record<string, unknown>
}

function string(value: unknown, label: string): string {
  if (typeof value !== 'string' || !value) throw new Error(`dsh-kg: ${label} must be a non-empty string`)
  return value
}

function number(value: unknown, label: string): number {
  if (typeof value !== 'number' || !Number.isFinite(value)) throw new Error(`dsh-kg: ${label} must be a finite number`)
  return value
}

function recordWithCamelIds(value: unknown, label: string): Record<string, unknown> {
  const source = object(value, label)
  const result = { ...source }
  if (typeof source.source_id === 'string') result.sourceId = source.source_id
  if (typeof source.source_name === 'string') result.sourceName = source.source_name
  if (typeof source.chunk_id === 'string') result.chunkId = source.chunk_id
  if (typeof source.document_count === 'number') result.documentCount = source.document_count
  if (typeof source.chunk_count === 'number') result.chunkCount = source.chunk_count
  if (source.error === null || typeof source.error === 'string') result.error = source.error
  if (source.error_layer === null || typeof source.error_layer === 'string') result.errorLayer = source.error_layer
  if (source.error_stage === null || typeof source.error_stage === 'string') result.errorStage = source.error_stage
  return result
}

function parseSource(value: unknown): KgSource {
  const result = recordWithCamelIds(value, 'source')
  return { ...result, id: string(result.id, 'source.id'), name: string(result.name, 'source.name') } as KgSource
}

function parseDocument(value: unknown): KgDocument {
  const result = recordWithCamelIds(value, 'document')
  if (result.progress !== undefined && !Number.isInteger(result.progress)) throw new Error('dsh-kg: document.progress must be an integer percentage')
  return { ...result, id: string(result.id, 'document.id') } as KgDocument
}

function nullableString(value: unknown, label: string): string | null {
  if (value === null) return null
  return string(value, label)
}

function parseJob(value: unknown): KgJob {
  const source = object(value, 'job')
  const jobTypes = ['process_document', 'reprocess_document', 'delete_document', 'sync_source', 'index_universe', 'octx_preflight', 'octx_import', 'octx_export', 'octx_gc_installation', 'octx_gc_transfer'] as const
  const jobStatuses = ['queued', 'running', 'paused', 'succeeded', 'failed'] as const
  const type = string(source.type, 'job.type')
  const status = string(source.status, 'job.status')
  if (!(jobTypes as readonly string[]).includes(type)) throw new Error('dsh-kg: job.type is unsupported')
  if (!(jobStatuses as readonly string[]).includes(status)) throw new Error('dsh-kg: job.status is unsupported')
  const optionalProgress = typeof source.progress === 'number' ? { progress: source.progress } : {}
  const optionalAttempts = typeof source.attempts === 'number' ? { attempts: source.attempts } : {}
  const optionalError = source.error === null || typeof source.error === 'string' ? { error: source.error } : {}
  return {
    id: string(source.id, 'job.id'),
    type: type as KgJob['type'],
    status: status as KgJob['status'],
    sourceId: nullableString(source.source_id, 'job.source_id'),
    documentId: nullableString(source.document_id, 'job.document_id'),
    ...optionalProgress,
    ...optionalAttempts,
    ...optionalError,
  }
}

function parseCapability(value: unknown): KgCapabilityDescriptor {
  const root = object(value, 'capability response')
  if (root.schemaVersion !== 1) throw new Error('dsh-kg: capability response requires schemaVersion 1')
  if (!Array.isArray(root.capabilities) || !root.capabilities.every(item => typeof item === 'string')) {
    throw new Error('dsh-kg: capability response capabilities must be strings')
  }
  let upload: KgCapabilityDescriptor['upload']
  if (root.upload !== undefined) {
    const candidate = object(root.upload, 'capability response upload')
    if (!Number.isInteger(candidate.maxMb) || (candidate.maxMb as number) <= 0) {
      throw new Error('dsh-kg: capability response upload.maxMb must be a positive integer')
    }
    if (!Array.isArray(candidate.extensions) || !candidate.extensions.every(item => typeof item === 'string' && item.length > 0 && !item.startsWith('.'))) {
      throw new Error('dsh-kg: capability response upload.extensions must omit leading dots')
    }
    upload = { maxMb: candidate.maxMb as number, extensions: candidate.extensions as string[] }
  }
  const defaultSourceId = root.defaultSourceId
  if (defaultSourceId !== undefined && defaultSourceId !== null && (typeof defaultSourceId !== 'string' || !defaultSourceId)) {
    throw new Error('dsh-kg: capability response defaultSourceId must be a non-empty string or null')
  }
  return {
    schemaVersion: 1,
    capabilities: root.capabilities as string[],
    ...(upload === undefined ? {} : { upload }),
    ...(defaultSourceId === undefined ? {} : { defaultSourceId }),
  }
}

function parseSearchImages(value: unknown): readonly KgImageHit[] {
  if (!Array.isArray(value)) return []
  return value.flatMap((item, index): readonly KgImageHit[] => {
    const image = object(item, `search response images[${index}]`)
    if (typeof image.id !== 'string' || typeof image.image_url !== 'string' || !image.image_url) return []
    const { citation } = citationFields(image.citation)
    return [{
      id: image.id,
      ...(citation && citation.documentId === image.document_id ? { citation } : {}),
      ...(typeof image.chunk_id === 'string' && image.chunk_id && (!image.context_status || image.context_status === 'chunk')
        ? { chunkId: image.chunk_id } : {}),
      ...(typeof image.match_kind === 'string' && image.match_kind ? { matchKind: image.match_kind } : {}),
      ...(typeof image.context_status === 'string' && image.context_status ? { contextStatus: image.context_status } : {}),
      ...(typeof image.reason === 'string' && image.reason ? { reason: image.reason } : {}),
      sourceId: typeof image.source_id === 'string' ? image.source_id : '',
      sourceName: typeof image.source_name === 'string' ? image.source_name : null,
      documentId: typeof image.document_id === 'string' ? image.document_id : '',
      imageUrl: image.image_url,
      caption: typeof image.caption === 'string' ? image.caption : '',
      heading: typeof image.heading === 'string' ? image.heading : '',
      score: typeof image.score === 'number' && Number.isFinite(image.score) ? image.score : 0,
    }]
  })
}

function encodePath(value: string): string {
  return encodeURIComponent(value)
}

/** Encode a canonical local KG evidence reference. */
export function encodeLocalEvidenceRef(ref: LocalEvidenceRef): string {
  return Buffer.from(JSON.stringify({ v: 1, sourceId: ref.sourceId, chunkId: ref.chunkId, revision: ref.revision }), 'utf8').toString('base64url')
}

/** Decode and strictly validate a canonical local KG evidence reference. */
export function decodeLocalEvidenceRef(encoded: string): LocalEvidenceRef {
  try {
    if (encoded.length > 4096) throw new Error('evidence reference is too long')
    if (!encoded || !/^[A-Za-z0-9_-]+$/.test(encoded)) throw new Error('invalid alphabet')
    const decoded = Buffer.from(encoded, 'base64url').toString('utf8')
    const value = object(JSON.parse(decoded), 'evidence reference')
    const revision = value.revision
    if (revision !== undefined && (typeof revision !== 'string' || !/^[a-f0-9]{64}$/u.test(revision))) throw new Error('invalid revision')
    if (value.v !== 1) throw new Error('unsupported version')
    const ref = {
      v: 1 as const, sourceId: string(value.sourceId, 'evidence reference sourceId'), chunkId: string(value.chunkId, 'evidence reference chunkId'),
      ...(revision === undefined ? {} : { revision }),
    }
    if (encodeLocalEvidenceRef(ref) !== encoded) throw new Error('non-canonical encoding')
    return ref
  } catch (error) {
    throw new Error(`dsh-kg: invalid local evidence reference: ${error instanceof Error ? error.message : String(error)}`)
  }
}

function requestSignal(init: RequestInit, signal: AbortSignal): AbortSignal {
  if (init.signal === undefined || init.signal === null || init.signal === signal) return signal
  return AbortSignal.any([init.signal, signal])
}

const DOWNLOAD_IMAGE_TYPES = new Set(['image/png', 'image/jpeg', 'image/webp', 'image/gif'])

/** Bound the decoded stream too, including chunked and compressed responses. */
export async function readBounded(response: Response, maxBytes: number): Promise<Buffer> {
  const reader = response.body?.getReader()
  if (!reader) throw new Error('dsh-kg: empty response')
  const chunks: Uint8Array[] = []
  let size = 0
  if (Number(response.headers.get('content-length')) <= maxBytes) {
    for (;;) {
      const chunk = await reader.read()
      if (chunk.done) return Buffer.concat(chunks, size)
      size += chunk.value.byteLength
      if (size > maxBytes) break
      chunks.push(chunk.value)
    }
  }
  await reader.cancel()
  throw new KgApiError(413, 'too_large', 'KG asset exceeds the size limit', undefined, undefined, undefined, undefined)
}

function invalidImageUrl(): never {
  throw new KgApiError(400, 'invalid_image_url', 'Expected a KG source image asset URL on the connected origin', undefined, undefined, undefined, undefined)
}

function assetUrl(apiUrl: string, value: string): URL {
  const base = new URL(apiUrl.endsWith('/') ? apiUrl : apiUrl + '/')
  const url = new URL(value, base)
  // The API emits /api/v1 even behind a reverse proxy. Preserve the
  // configured prefix on both search results and direct image reads.
  if (url.origin === base.origin && base.pathname.endsWith('/api/v1/') && !url.pathname.startsWith(base.pathname + 'sources/')) {
    if (url.pathname.startsWith('/api/v1/sources/')) {
      url.pathname = base.pathname + url.pathname.slice('/api/v1/'.length)
    } else if (url.pathname.startsWith('/sources/')) {
      url.pathname = base.pathname + url.pathname.slice(1)
    }
  }
  return url
}

export function imageAssetTarget(apiUrl: string, value: string) {
  const base = new URL(apiUrl)
  let url: URL
  try { url = assetUrl(apiUrl, value) } catch { return invalidImageUrl() }
  const basePath = base.pathname.replace(/\/+$/u, '')
  const match = url.pathname.startsWith(`${basePath}/sources/`)
    ? /^\/sources\/([^/]+)\/assets\/[^/]+\/images\/(.+)$/u.exec(url.pathname.slice(basePath.length))
    : null
  if (url.origin !== base.origin || url.username || url.password || url.hash || match === null) invalidImageUrl()
  if ([...url.searchParams.keys()].some(key => key !== 'publication')) invalidImageUrl()
  const sourceId = decodeURIComponent(match[1]!)
  const name = decodeURIComponent(match[2]!.split('/').at(-1)!)
  if (!sourceId || !name) invalidImageUrl()
  return { url, sourceId, name }
}

/** REST client for the public KG dsh, source, search, chunk, and document endpoints. */
export class KgApiClient {
  /** @param descriptor - resolved local KG connection. @param fetch - injectable HTTP implementation. */
  constructor(
    private readonly descriptor: KgConnectionDescriptor,
    private readonly fetch: typeof globalThis.fetch = globalThis.fetch,
  ) {}

  private async requestJson(path: string, init: RequestInit, signal: AbortSignal): Promise<unknown> {
    const headers: Record<string, string> = {}
    if (init.headers instanceof Headers) {
      for (const [name, value] of init.headers.entries()) headers[name] = value
    } else if (Array.isArray(init.headers)) {
      for (const [name, value] of init.headers) headers[name] = value
    } else if (init.headers !== undefined) {
      Object.assign(headers, init.headers)
    }
    headers.Authorization = `Bearer ${this.descriptor.accessToken}`
    let response: Response
    try {
      response = await this.fetch(`${this.descriptor.apiUrl}${path}`, {
        ...init,
        redirect: 'error',
        headers,
        signal: requestSignal(init, signal),
      })
    } catch (error) {
      if (signal.aborted) throw signal.reason
      const message = error instanceof Error ? error.message : String(error)
      throw new Error(`dsh-kg: KG API request failed: ${this.redact(message)}`)
    }
    let payload: unknown
    try {
      payload = await response.json()
    } catch {
      if (!response.ok) throw new KgApiError(response.status, 'http_error', this.redact(response.statusText || 'request failed'), undefined, undefined, undefined, undefined)
      throw new Error(`dsh-kg: KG API ${response.status} returned invalid JSON`)
    }
    if (!response.ok) {
      const root = typeof payload === 'object' && payload !== null ? payload as Record<string, unknown> : {}
      const candidate = typeof root.error === 'object' && root.error !== null ? root.error as Record<string, unknown> : {}
      const parsed: KgErrorPayload = {
        code: typeof candidate.code === 'string' ? candidate.code : 'http_error',
        message: typeof candidate.message === 'string' ? candidate.message : response.statusText || 'request failed',
        ...(typeof candidate.retryable === 'boolean' ? { retryable: candidate.retryable } : {}),
        ...(typeof candidate.request_id === 'string' ? { request_id: candidate.request_id } : {}),
        ...(typeof candidate.layer === 'string' ? { layer: candidate.layer } : {}),
        ...(typeof candidate.stage === 'string' ? { stage: candidate.stage } : {}),
      }
      throw new KgApiError(
        response.status,
        this.redact(parsed.code),
        this.redact(parsed.message),
        parsed.retryable,
        parsed.request_id === undefined ? undefined : this.redact(parsed.request_id),
        parsed.layer === undefined ? undefined : this.redact(parsed.layer),
        parsed.stage === undefined ? undefined : this.redact(parsed.stage),
      )
    }
    return payload
  }

  private redact(message: string): string {
    return message.split(this.descriptor.accessToken).join('<redacted>')
  }

  /** Resolve KG's origin-relative asset paths so callers receive a complete address. */
  private absoluteUrl(value: string): string {
    try {
      return assetUrl(this.descriptor.apiUrl, value).href
    } catch {
      return value
    }
  }

  private json(method: string, body: unknown): RequestInit {
    return { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }
  }

  /** Check whether the KG API process is alive. */
  health(signal: AbortSignal): Promise<unknown> { return this.requestJson('/system/health', {}, signal) }

  /** Read exact rows without granting connectors access to indexing or page images. */
  async searchPcd(request: PcdRequest, signal: AbortSignal): Promise<PcdResponse> {
    const result = await this.requestJson('/manufacturing/pcd/search', this.json('POST', { page_size: 10, ...request }), signal)
    return checkedPcdResponse(result, request)
  }

  /** Check whether KG storage and knowledge runtime are ready. */
  ready(signal: AbortSignal): Promise<unknown> { return this.requestJson('/system/ready', {}, signal) }

  /** Read the versioned dsh integration capabilities. */
  async capabilities(signal: AbortSignal): Promise<KgCapabilityDescriptor> {
    return parseCapability(await this.requestJson('/system/dsh', {}, signal))
  }

  /** List all local knowledge sources. */
  async listSources(signal: AbortSignal): Promise<readonly KgSource[]> {
    const value = await this.requestJson('/sources', {}, signal)
    if (!Array.isArray(value)) throw new Error('dsh-kg: source list must be an array')
    return value.map(parseSource)
  }

  /** Create one file-upload or configured KG source. */
  async createSource(request: CreateSourceRequest, signal: AbortSignal): Promise<KgSource> {
    return parseSource(await this.requestJson('/sources', this.json('POST', {
      name: request.name,
      description: request.description ?? '',
      connector_kind: request.connectorKind ?? 'file_upload',
      config: request.config ?? {},
    }), signal))
  }

  /** Search one or more sources using KG's structured workspace response. */
  async search(request: KgSearchRequest, signal: AbortSignal): Promise<KgSearchResult> {
    const fields = {
      query: request.query,
      ...(request.sourceIds === undefined ? {} : { source_ids: request.sourceIds }),
      ...(request.topK === undefined ? {} : { top_k: request.topK }),
      ...(request.strategy === undefined ? {} : { strategy: request.strategy }),
    }
    let payload: unknown
    if (request.image) {
      signal.throwIfAborted()
      const { mediaType, data } = request.image
      const form = new FormData()
      for (const [name, value] of Object.entries(fields)) form.set(name, typeof value === 'string' ? value : JSON.stringify(value))
      form.set('file', new Blob([Uint8Array.from(data)], { type: mediaType }), `query.${mediaType.slice('image/'.length)}`)
      payload = await this.requestJson('/search/image', { method: 'POST', body: form }, signal)
    } else {
      payload = await this.requestJson('/search', this.json('POST', { ...fields, save_exploration: false }), signal)
    }
    const root = object(payload, 'search response')
    if (!Array.isArray(root.sections)) throw new Error('dsh-kg: search response sections must be an array')
    const sections = root.sections.flatMap((item, index): readonly KgSearchSection[] => {
      const section = object(item, `search response sections[${index}]`)
      if (section.source_id === null || section.chunk_id === null) return []
      return [{
        sourceId: string(section.source_id, `search section ${index} source_id`),
        sourceName: section.source_name === null || section.source_name === undefined ? null : string(section.source_name, `search section ${index} source_name`),
        chunkId: string(section.chunk_id, `search section ${index} chunk_id`),
        ...citationFields(section.citation),
        heading: typeof section.heading === 'string' ? section.heading : '',
        content: string(section.content, `search section ${index} content`),
        score: number(section.score, `search section ${index} score`),
        rank: number(section.rank, `search section ${index} rank`),
      }]
    })
    return {
      query: request.image && root.query === '' ? '' : string(root.query, 'search response query'),
      sections,
      images: parseSearchImages(root.images).map(image => ({ ...image, imageUrl: this.absoluteUrl(image.imageUrl) })),
      summary: typeof root.summary === 'string' ? root.summary : '',
      stats: object(root.stats, 'search response stats'),
    }
  }

  async downloadImage(imageUrl: string, signal: AbortSignal, maxBytes: number): Promise<KgDownloadedImage> {
    return this.fetchImage(imageAssetTarget(this.descriptor.apiUrl, imageUrl), signal, maxBytes)
  }

  async downloadFormula(request: FormulaRequest, signal: AbortSignal): Promise<KgDownloadedImage> {
    const { sourceId, chunkId, index, revision, maxBytes } = request
    if (!Number.isSafeInteger(index) || index < 1
      || [sourceId, chunkId].some(id => !id || id === '.' || id === '..' || /[\\/]/u.test(id))) invalidImageUrl()
    const url = new URL(`${this.descriptor.apiUrl}/sources/${encodePath(sourceId)}/chunks/${encodePath(chunkId)}/formula-image`)
    url.searchParams.set('index', String(index))
    if (revision) url.searchParams.set('revision', revision)
    const image = await this.fetchImage({ url, sourceId, name: 'formula' }, signal, maxBytes)
    const ext = image.mediaType === 'image/jpeg' ? 'jpg' : image.mediaType.slice(6)
    return { ...image, name: `formula-${index}.${ext}` }
  }

  private async fetchImage(target: ReturnType<typeof imageAssetTarget>, signal: AbortSignal, maxBytes: number): Promise<KgDownloadedImage> {
    let response: Response
    try {
      response = await this.fetch(target.url.href, {
        headers: { Authorization: `Bearer ${this.descriptor.accessToken}` },
        redirect: 'error',
        signal,
      })
    } catch (error) {
      if (signal.aborted) throw signal.reason
      const message = error instanceof Error ? error.message : String(error)
      throw new Error(`dsh-kg: KG image request failed: ${this.redact(message)}`)
    }
    if (!response.ok) {
      throw new KgApiError(response.status, 'image_download_failed', this.redact(response.statusText || 'image request failed'), undefined, undefined, undefined, undefined)
    }
    const mediaType = response.headers.get('content-type')?.split(';', 1)[0]?.trim().toLowerCase() ?? ''
    if (!DOWNLOAD_IMAGE_TYPES.has(mediaType)) {
      throw new KgApiError(415, 'invalid_image_type', `KG image asset returned unsupported media type ${mediaType || 'unknown'}`, undefined, undefined, undefined, undefined)
    }
    const data = await readBounded(response, maxBytes).catch(error => {
      if (error instanceof KgApiError && error.status === 413) {
        throw new KgApiError(413, 'image_too_large', `KG image exceeds the ${maxBytes}-byte attachment limit`, undefined, undefined, undefined, undefined)
      }
      throw error
    })
    return {
      imageUrl: target.url.href, sourceId: target.sourceId, name: target.name,
      mediaType: mediaType as KgDownloadedImage['mediaType'],
      data: new Uint8Array(data.buffer, data.byteOffset, data.byteLength),
    }
  }

  /** Read one complete chunk by its source-local identifiers. */
  async readChunk(sourceId: string, chunkId: string, signal: AbortSignal): Promise<KgChunk> {
    const value = recordWithCamelIds(await this.requestJson(`/sources/${encodePath(sourceId)}/chunks/${encodePath(chunkId)}`, {}, signal), 'chunk')
    const { citation, ...fields } = value
    const content = typeof value.content === 'string' ? value.content : typeof value.text === 'string' ? value.text : undefined
    return {
      ...fields,
      ...citationFields(citation),
      sourceId: typeof value.sourceId === 'string' ? value.sourceId : sourceId,
      chunkId: string(value.chunkId, 'chunk.chunk_id'),
      content: string(content, 'chunk content'),
    } as KgChunk
  }

  /** List documents belonging to one source. */
  async listDocuments(sourceId: string, signal: AbortSignal): Promise<readonly KgDocument[]> {
    const value = await this.requestJson(`/sources/${encodePath(sourceId)}/documents`, {}, signal)
    if (!Array.isArray(value)) throw new Error('dsh-kg: document list must be an array')
    return value.map(parseDocument)
  }

  /** Get one document and its current processing status. */
  async getDocument(sourceId: string, documentId: string, signal: AbortSignal): Promise<KgDocument> {
    return parseDocument(await this.requestJson(`/sources/${encodePath(sourceId)}/documents/${encodePath(documentId)}`, {}, signal))
  }

  /** Upload bytes already read through dsh FS as one multipart document. */
  async uploadFile(upload: KgFileUpload, signal: AbortSignal): Promise<KgDocument> {
    const form = new FormData()
    const bytes = Uint8Array.from(upload.bytes)
    form.set('file', new Blob([bytes.buffer], { type: upload.contentType }), upload.filename)
    return parseDocument(await this.requestJson(`/sources/${encodePath(upload.sourceId)}/documents`, { method: 'POST', body: form }, signal))
  }

  /** Ingest text or messages without waiting for background parsing. */
  async ingestText(ingest: KgTextIngest, signal: AbortSignal): Promise<KgDocument> {
    return parseDocument(await this.requestJson(`/sources/${encodePath(ingest.sourceId)}/documents/ingest`, this.json('POST', {
      text: ingest.text,
      ...(ingest.title === undefined ? {} : { title: ingest.title }),
      ...(ingest.messages === undefined ? {} : { messages: ingest.messages }),
    }), signal))
  }

  /** Queue reprocessing for one document. */
  async reprocessDocument(sourceId: string, documentId: string, signal: AbortSignal): Promise<KgReprocessJob> {
    const job = parseJob(await this.requestJson(`/sources/${encodePath(sourceId)}/documents/${encodePath(documentId)}/reprocess`, { method: 'POST' }, signal))
    if (job.type !== 'process_document') throw new Error('dsh-kg: reprocess job.type must be process_document')
    return job as KgReprocessJob
  }

  /** Request document deletion after dsh approval and return the accepted job. */
  async deleteDocument(sourceId: string, documentId: string, signal: AbortSignal): Promise<KgDeleteJob> {
    const job = parseJob(await this.requestJson(`/sources/${encodePath(sourceId)}/documents/${encodePath(documentId)}`, { method: 'DELETE' }, signal))
    if (job.type !== 'delete_document') throw new Error('dsh-kg: delete job.type must be delete_document')
    return job as KgDeleteJob
  }
}
