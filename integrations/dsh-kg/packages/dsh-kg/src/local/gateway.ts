import {
  decodeLocalEvidenceRef,
  encodeLocalEvidenceRef,
  type CreateSourceRequest,
  type FormulaRequest,
  type KgApiClient,
  type KgChunk,
  type KgCitation,
  type KgDeleteJob,
  type KgDocument,
  type KgFileUpload,
  type KgDownloadedImage,
  type KgImageHit,
  type KgReprocessJob,
  type KgSearchRequest,
  type KgSource,
  type KgTextIngest,
} from './api-client.js'
import type { KgCapabilityDescriptor } from '../connection/types.js'
import type { PcdRequest, PcdResponse } from './pcd.js'

/** One search section with an opaque read reference for the model-facing tool. */
export interface KgEvidence {
  readonly citation?: KgCitation
  readonly evidenceRef: string
  readonly sourceId: string
  readonly sourceName: string | null
  readonly chunkId: string
  readonly heading: string
  readonly content: string
  readonly score: number
  readonly rank: number
}

/** Stable local search output independent of KG's wire field names. */
export interface KgGatewaySearchResult {
  readonly query: string
  readonly evidences: readonly KgEvidence[]
  readonly images: readonly KgImageHit[]
  readonly summary: string
  readonly stats: Readonly<Record<string, unknown>>
}

/** Stable operations consumed by local dsh-kg tools and diagnostics. */
export interface KgGateway {
  /** Release optional transport resources owned by a custom gateway. */
  close?(): void | Promise<void>
  health(signal: AbortSignal): Promise<unknown>
  ready(signal: AbortSignal): Promise<unknown>
  capabilities(signal: AbortSignal): Promise<KgCapabilityDescriptor>
  listSources(signal: AbortSignal): Promise<readonly KgSource[]>
  createSource(request: CreateSourceRequest, signal: AbortSignal): Promise<KgSource>
  search(request: KgSearchRequest, signal: AbortSignal): Promise<KgGatewaySearchResult>
  searchPcd(request: PcdRequest, signal: AbortSignal): Promise<PcdResponse>
  read(request: { readonly evidenceRef: string }, signal: AbortSignal): Promise<KgChunk>
  readImage(request: { readonly imageUrl: string; readonly maxBytes: number }, signal: AbortSignal): Promise<KgDownloadedImage>
  readFormula(request: FormulaRequest, signal: AbortSignal): Promise<KgDownloadedImage>
  listDocuments(sourceId: string, signal: AbortSignal): Promise<readonly KgDocument[]>
  getDocument(sourceId: string, documentId: string, signal: AbortSignal): Promise<KgDocument>
  uploadFile(request: KgFileUpload, signal: AbortSignal): Promise<KgDocument>
  ingestText(request: KgTextIngest, signal: AbortSignal): Promise<KgDocument>
  reprocessDocument(sourceId: string, documentId: string, signal: AbortSignal): Promise<KgReprocessJob>
  deleteDocument(sourceId: string, documentId: string, signal: AbortSignal): Promise<KgDeleteJob>
}

/** Adapt the KG REST client to stable camel-case domain operations. */
export function createKgGateway(api: KgApiClient): KgGateway {
  return {
    health: signal => api.health(signal),
    ready: signal => api.ready(signal),
    capabilities: signal => api.capabilities(signal),
    listSources: signal => api.listSources(signal),
    createSource: (request, signal) => api.createSource(request, signal),
    searchPcd: (request, signal) => api.searchPcd(request, signal),
    async search(request, signal) {
      const result = await api.search(request, signal)
      return {
        query: result.query,
        summary: result.summary,
        stats: result.stats,
        images: result.images,
        evidences: result.sections.map(section => ({
          ...section,
          evidenceRef: encodeLocalEvidenceRef({
            v: 1, sourceId: section.sourceId, chunkId: section.chunkId,
            ...(section.content.includes('$$') && section.citation ? { revision: section.citation.revision } : {}),
          }),
        })),
      }
    },
    read(request, signal) {
      const ref = decodeLocalEvidenceRef(request.evidenceRef)
      return api.readChunk(ref.sourceId, ref.chunkId, signal)
    },
    readImage: (request, signal) => api.downloadImage(request.imageUrl, signal, request.maxBytes),
    readFormula: (request, signal) => api.downloadFormula(request, signal),
    listDocuments: (sourceId, signal) => api.listDocuments(sourceId, signal),
    getDocument: (sourceId, documentId, signal) => api.getDocument(sourceId, documentId, signal),
    uploadFile: (request, signal) => api.uploadFile(request, signal),
    ingestText: (request, signal) => api.ingestText(request, signal),
    reprocessDocument: (sourceId, documentId, signal) => api.reprocessDocument(sourceId, documentId, signal),
    deleteDocument: (sourceId, documentId, signal) => api.deleteDocument(sourceId, documentId, signal),
  }
}
