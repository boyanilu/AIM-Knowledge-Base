import { defineTool, type ValueSchemaSpec } from '@deepseek-ai/dsh-tools'
import type { KgConnectionManager } from '../connection/manager.js'
import type { ResolvedConfig, ResolvedEmbeddedConfig } from '../config.js'
import type { KgImageHit } from '../local/api-client.js'
import type { CitationFields, LinkCitation } from '../local/citations.js'
import { presentSearchCall } from '../presentation.js'
import type { KgRuntimeClient } from '../runtime/client.js'
import { DEFAULT_SEARCH_LIMITS, MAX_QUERY_CHARS, type SearchResult } from '../runtime/protocol.js'
import { localInputError, localOperation, requireToolCapability } from './local.js'
import { CITATION_PROPERTIES, SEARCH_OUTPUT_SCHEMA, renderCitation, renderSearch } from './output.js'
import { currentImageQuery, type SearchImageStore } from './search-image.js'

interface SearchOutput {
  query: string
  evidences: Array<{ evidenceRef: string; namespaceId: string; sourceId: string; title: string; excerpt: string; score?: number }>
}

const LOCAL_SEARCH_OUTPUT_SCHEMA = {
  type: 'object', additionalProperties: false, properties: {
    query: { type: 'string', required: true },
    imageIndex: { type: 'integer' }, imageError: { type: 'string' },
    retrieval: { type: 'object', additionalProperties: false, properties: {
      requestedStrategy: { type: 'string', required: true }, effectiveStrategy: { type: 'string', required: true },
      fallbackUsed: { type: 'boolean', required: true },
    } },
    hasMore: { type: 'boolean' },
    evidences: { type: 'array', required: true, items: {
      type: 'object', additionalProperties: false, properties: {
        evidenceRef: { type: 'string', required: true }, sourceId: { type: 'string', required: true },
        ...CITATION_PROPERTIES,
        sourceName: { oneOf: [{ type: 'string' }, { type: 'null' }], required: true },
        chunkId: { type: 'string', required: true }, title: { type: 'string', required: true },
        excerpt: { type: 'string', required: true }, score: { type: 'number', required: true }, rank: { type: 'integer', required: true },
      },
    } },
    images: { type: 'array', required: true, items: {
      type: 'object', additionalProperties: false, properties: {
        id: { type: 'string', required: true }, sourceId: { type: 'string', required: true },
        ...CITATION_PROPERTIES,
        sourceName: { oneOf: [{ type: 'string' }, { type: 'null' }], required: true },
        documentId: { type: 'string', required: true }, imageUrl: { type: 'string', required: true },
        chunkId: { type: 'string' }, matchKind: { type: 'string' },
        contextStatus: { type: 'string' }, reason: { type: 'string' },
        caption: { type: 'string', required: true }, heading: { type: 'string', required: true },
        score: { type: 'number', required: true },
      },
    } },
  },
} as const satisfies ValueSchemaSpec

interface LocalSearchValue {
  imageIndex?: number
  imageError?: string
  retrieval?: { requestedStrategy: string; effectiveStrategy: string; fallbackUsed: boolean }
  hasMore?: boolean
  evidences: Array<CitationFields & { sourceName: string | null; sourceId: string; title: string; excerpt: string; score: number; evidenceRef: string }>
  images: Array<CitationFields & Omit<KgImageHit, 'citation'>>
}

function renderImage(image: LocalSearchValue['images'][number]): string {
  const label = image.caption || image.heading || 'Knowledge base image'
  const title = image.caption && image.heading ? `${label} — ${image.heading}` : label
  const provenance = [
    image.sourceName, image.documentId && `document ${image.documentId}`, image.chunkId && `chunk ${image.chunkId}`,
    image.matchKind && `match: ${image.matchKind}`, image.contextStatus && `location: ${image.contextStatus}`, image.reason,
  ].filter(Boolean).join(', ')
  return `- ${title}${provenance ? ` (${provenance})` : ''}: ${image.imageUrl}${renderCitation(image)}`
}

function renderLocalSearch(value: unknown): string {
  const result = value as LocalSearchValue
  const notice = result.retrieval?.requestedStrategy === 'multi_jev' && result.retrieval.fallbackUsed
    ? 'JEV scoring did not complete; coarse retrieval results are shown.\n\n' : ''
  const imageQuery = result.imageIndex ? `Input image #${result.imageIndex}. ` : ''
  const imageWarning = result.imageError ? `Image search incomplete (${result.imageError}). Do not infer absence.\n` : ''
  const empty = result.images.length ? 'No text passages matched. Image results follow.'
    : result.imageError ? 'No text passages returned.' : 'No KG evidence matched the query.'
  const evidence = result.evidences.length === 0
    ? empty
    : result.evidences.map((item, index) =>
      `${index + 1}. [${item.sourceName ?? item.sourceId}] ${item.title} (score ${item.score.toFixed(3)})\n   ${item.excerpt}\n   evidence_ref: ${item.evidenceRef}${renderCitation(item)}`,
    ).join('\n\n')
  const more = result.hasMore ? '\n\nMore matches exist.' : ''
  const images = result.images.length === 0 ? '' : '\n\nImages:\n' + result.images.map(renderImage).join('\n')
  return notice + imageQuery + imageWarning + evidence + more + images
}

function searchResult(value: unknown): SearchOutput {
  if (value === null || typeof value !== 'object' || !('evidences' in value)) throw new Error('KG runtime returned the wrong search result type')
  return value as SearchOutput
}

function createEmbeddedSearchTool(client: KgRuntimeClient, config: ResolvedEmbeddedConfig) {
  const limits = client.searchLimits ?? DEFAULT_SEARCH_LIMITS
  const allowed = new Set<string>(config.namespaces.map(namespace => namespace.id))
  const labels = new Map(config.namespaces.map(namespace => [namespace.id, namespace.label]))
  return defineTool({
    name: 'kg_search',
    description: 'Search configured embedded KG namespaces for citable excerpts and their opaque evidence_ref values.',
    parameters: {
      query: { type: 'string', required: true, description: `Nonblank question, terms or identifier. Up to ${limits.queryChars} characters.` },
      namespaces: { type: 'array', items: { type: 'string' }, description: `Configured namespace IDs. Omit for all. Select at most ${limits.namespaces} per search.` },
      mode: { type: 'string', enum: ['fast', 'precise'], description: `Fast vector search or precise expansion. Backends without BM25, including plain pgvector, use vector search for both modes. Defaults to ${config.defaultMode}.` },
      limit: { type: 'integer', description: `Positive result count. Defaults to ${config.maxResults} and is capped there.` },
    },
    output: { schema: SEARCH_OUTPUT_SCHEMA, render: (_args, value) => [{ type: 'text', text: renderSearch(value as unknown as SearchResult, labels) }] },
    timeoutMs: config.requestTimeoutMs,
    isConcurrencySafe: () => true,
    async execute(args, exec) {
      const query = args.query.trim()
      if (!query) throw new Error('kg_search query must not be empty')
      if (Array.from(query).length > limits.queryChars) throw new Error(`Shorten the kg_search query to at most ${limits.queryChars} characters`)
      const namespaces = args.namespaces ?? config.namespaces.map(namespace => namespace.id)
      if (namespaces.length === 0 || namespaces.some(namespace => !allowed.has(namespace))) throw new Error('kg_search namespaces must be configured')
      if (namespaces.length > limits.namespaces) throw new Error(`Select at most ${limits.namespaces} namespaces per kg_search request. Split a larger selection across searches.`)
      const requestedLimit = args.limit ?? config.maxResults
      if (!Number.isInteger(requestedLimit) || requestedLimit < 1) throw new Error('kg_search limit must be positive')
      return searchResult(await client.request('search', {
        query, namespaces: [...new Set(namespaces)], mode: args.mode ?? config.defaultMode,
        limit: Math.min(requestedLimit, config.maxResults),
      }, exec.signal))
    },
    presentCall: args => presentSearchCall(args),
  })
}

function createLocalSearchTool(manager: Pick<KgConnectionManager, 'ensureConnected'>, cite?: LinkCitation, store?: SearchImageStore, features?: readonly string[]) {
  const jev = !features || features.includes('jev')
  const strategies = ['vector', 'multi', 'multi_es_fast'] as const
  return defineTool({
    name: 'kg_search',
    description: 'Search local KG knowledge bases for passages, opaque evidence_ref values and images. Copy returned citation_href paths into Markdown citations.',
    parameters: {
      query: { type: 'string', description: 'Text search terms, including document titles. Required unless image_index is set. Up to 4,000 characters.' },
      image_index: { type: 'integer', description: 'One-based image number in the current user message. Uses the original user text, ignoring query. Only for requested KG image searches.' },
      source_ids: { type: 'array', items: { type: 'string' }, description: 'Nonempty array of KB IDs from kg_list_sources (sources[].id). The server caps distinct IDs at 16 by default (configurable from 1 to 256). Omit to let the server select visible sources within that cap. Never pass names or titles.' },
      strategy: {
        type: 'string', enum: jev ? [...strategies, 'multi_jev'] : strategies,
        description: 'Use vector for fast Q&A. Omit for the configured KG default.'
          + (jev ? ' Use multi_jev for JEV reranking. It requires a configured scoring service and lexical search support.' : ''),
      },
      limit: { type: 'integer', description: 'Maximum results per query, 1–50. Omit to use KG top_k.' },
    },
    output: { schema: LOCAL_SEARCH_OUTPUT_SCHEMA, render: (_args, value) => [{ type: 'text', text: renderLocalSearch(value) }] },
    // KG bounds recall and JEV ranking. Forward host cancellation without
    // applying the short discovery/read deadline to a multi-source search.
    isConcurrencySafe: () => true,
    execute(args, exec) {
      return localOperation(manager, exec.signal, async connection => {
        requireToolCapability(connection, 'kg_search')
        const query = args.query?.trim() ?? ''
        if (!query && args.image_index === undefined) localInputError('kg_search requires a nonblank query or image_index')
        if (args.image_index === undefined && Array.from(query).length > MAX_QUERY_CHARS) localInputError(`Shorten the kg_search query to at most ${MAX_QUERY_CHARS} characters`)
        if (args.image_index !== undefined && !connection.capabilities.capabilities.includes('knowledge.search.image')) {
          localInputError('This KG server does not support knowledge.search.image. Text search remains available.')
        }
        if (args.limit !== undefined && (!Number.isInteger(args.limit) || args.limit < 1 || args.limit > 50)) localInputError('kg_search limit must be an integer from 1 to 50')
        const sourceIds = args.source_ids?.map(value => value.trim()).filter(Boolean)
        if (args.source_ids !== undefined && sourceIds?.length === 0) localInputError('kg_search source_ids must contain a knowledge-base id')
        const input = args.image_index === undefined ? { query } : await currentImageQuery(args.image_index, exec, store)
        const result = await connection.gateway.search({
          ...input,
          ...(sourceIds === undefined ? {} : { sourceIds: [...new Set(sourceIds)] }),
          ...(args.limit === undefined ? {} : { topK: args.limit }),
          ...(args.strategy === undefined ? {} : { strategy: args.strategy }),
        }, exec.signal)
        return {
          query: result.query,
          ...(args.image_index === undefined ? {} : { imageIndex: args.image_index }),
          ...(typeof result.stats.image_error === 'string' && result.stats.image_error ? { imageError: result.stats.image_error } : {}),
          ...(jev && result.stats.requested_strategy === 'multi_jev' ? { retrieval: {
            requestedStrategy: 'multi_jev',
            effectiveStrategy: typeof result.stats.effective_strategy === 'string' ? result.stats.effective_strategy : 'multi_jev',
            fallbackUsed: result.stats.fallback_used === true,
          } } : {}),
          ...(result.stats.has_more === true ? { hasMore: true } : {}),
          evidences: await Promise.all(result.evidences.map(async evidence => ({
            ...await cite?.(connection, exec.agent?.id, evidence, exec.callId),
            evidenceRef: evidence.evidenceRef, sourceId: evidence.sourceId, sourceName: evidence.sourceName, chunkId: evidence.chunkId,
            title: evidence.heading || evidence.sourceName || evidence.chunkId, excerpt: evidence.content, score: evidence.score, rank: evidence.rank,
          }))),
          images: await Promise.all(result.images.map(async image => ({
            ...await cite?.(connection, exec.agent?.id, image, exec.callId),
            id: image.id, sourceId: image.sourceId, sourceName: image.sourceName, documentId: image.documentId,
            imageUrl: image.imageUrl, caption: image.caption, heading: image.heading, score: image.score,
            ...(image.chunkId && { chunkId: image.chunkId }),
            ...(image.matchKind && { matchKind: image.matchKind }),
            ...(image.contextStatus && { contextStatus: image.contextStatus }),
            ...(image.reason && { reason: image.reason }),
          }))),
        }
      })
    },
    presentCall: args => presentSearchCall(args),
  })
}

/** Build the mode-specific model-facing KG search tool. */
export function createSearchTool(client: KgRuntimeClient | Pick<KgConnectionManager, 'ensureConnected'>, config: ResolvedConfig, cite?: LinkCitation, store?: SearchImageStore, features?: readonly string[]) {
  return config.mode === 'embedded'
    ? createEmbeddedSearchTool(client as KgRuntimeClient, config)
    : createLocalSearchTool(client as Pick<KgConnectionManager, 'ensureConnected'>, cite, store, features)
}
