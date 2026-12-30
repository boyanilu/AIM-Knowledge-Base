import type { InferArgs, InferValue } from '@deepseek-ai/dsh-tools'
import type { CitationTarget } from './citations.js'

const text = { type: 'string' } as const
const count = { type: 'integer', required: true } as const

/** The CLI and the tool send exactly the same ordered filters to the API. */
export const PCD_PARAMETERS = {
  source_ids: { type: 'array', items: text, required: true, description: 'Explicit knowledge base IDs from kg_list_sources. Keep simulation and original sources separate.' },
  identifier: { ...text, description: 'One complete PCD number or identifier, including leading zeros.' },
  fastener: { ...text, description: 'Fastener designation.' },
  device: { ...text, description: 'Device number, preserving leading zeros.' },
  drawing: text, ref: { ...text, description: 'Referenced code, not the content of a standard.' },
  item: text, revision: text, row_no: { type: 'integer' },
  revision_mode: { ...text, enum: ['all', 'current', 'historical', 'unknown'], description: 'Default all. Use historical only for explicitly superseded revisions.' },
  layer_count: { type: 'integer', enum: [2, 3] },
  entry: { ...text, description: 'Entry-side material.' }, entry_mm: text,
  middle: { ...text, description: 'Middle layer material.' }, middle_mm: text,
  exit: { ...text, description: 'Exit-side material.' }, exit_mm: text,
  total_mm: text, offset: { type: 'integer' }, page_size: { type: 'integer', description: '1–10 rows per page.' },
} as const

export type PcdRequest = InferArgs<typeof PCD_PARAMETERS>

const rows = { type: 'array', items: { type: 'object', additionalProperties: true }, required: true } as const
export const PCD_RESULT = {
  type: 'object', additionalProperties: false, properties: {
    indexed_documents: count, incomplete_documents: count, issues: rows,
    document_count: count, row_count: count, hits: rows,
    next_offset: { oneOf: [{ type: 'integer' }, { type: 'null' }], required: true },
  },
} as const
export type PcdResponse = InferValue<typeof PCD_RESULT>

/** Refuse malformed scopes instead of dropping a filter or broadening a request. */
export function pcdInputError(input: PcdRequest): string | undefined {
  if (!input.source_ids?.length || input.source_ids.length > 256
    || input.source_ids.some(id => !/^[A-Za-z0-9_-]{1,64}$/u.test(id))) {
    return 'Specify 1–256 knowledge base IDs from kg_list_sources.'
  }
  for (const [field, value] of Object.entries(input)) {
    if (!Object.hasOwn(PCD_PARAMETERS, field) || (typeof value === 'string' && !value.trim())) {
      return 'Use only supported fields and omit unspecified filters.'
    }
  }
  if (input.page_size !== undefined && (input.page_size < 1 || input.page_size > 10)) return 'page_size must be 1–10.'
}

/** Reject mismatched responses before exposing rows to a model or to stdout. */
export function checkedPcdResponse(value: unknown, request: PcdRequest): PcdResponse {
  const data = value as PcdResponse
  if (!Array.isArray(data?.hits) || !Array.isArray(data.issues) || data.hits.length > (request.page_size ?? 10)
    || ![data.indexed_documents, data.incomplete_documents, data.document_count, data.row_count].every(n => Number.isInteger(n) && n >= 0)
    || (data.next_offset !== null && !Number.isInteger(data.next_offset))
    || data.hits.some(hit => typeof hit?.source_id !== 'string' || !request.source_ids.includes(hit.source_id)
      || !Number.isInteger(hit.row_no) || typeof hit.filename !== 'string' || typeof hit.simulated !== 'boolean')) {
    throw new Error('dsh-kg: invalid scoped search response')
  }
  // Keep the index only until the host has issued its own session-bound links.
  const hits = data.hits.map(hit => Object.fromEntries(Object.entries(hit).filter(([key]) => !['raw', 'bbox', 'citation_href'].includes(key))))
  return { ...data, hits }
}

/** Neither the CLI nor the model gets a reusable index ID or a link supplied by a document. */
export async function publicPcdResult(
  data: PcdResponse, link?: (target: CitationTarget) => Promise<string | undefined>,
): Promise<PcdResponse> {
  const hits = await Promise.all(data.hits.map(async ({ index_id, ...hit }) => {
    const { source_id, document_id, filename, page, row_no } = hit
    if (!link || typeof source_id !== 'string' || typeof document_id !== 'string' || typeof filename !== 'string'
      || typeof index_id !== 'string' || !/^[\w-]{1,64}$/u.test(index_id) || page !== 1
      || typeof row_no !== 'number' || !Number.isSafeInteger(row_no) || row_no < 1 || row_no > 999) return hit
    const href = await link({ sourceId: source_id, documentId: document_id, filename, revision: index_id, pcdRow: row_no })
    return href ? { ...hit, citation_href: href } : hit
  }))
  return { ...data, hits }
}
