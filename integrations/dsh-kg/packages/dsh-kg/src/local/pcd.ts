import type { InferArgs, InferValue } from '@deepseek-ai/dsh-tools'
import type { CitationTarget } from './citations.js'

const text = { type: 'string' } as const
const count = { type: 'integer', required: true } as const
const groups = [
  'document', 'row', 'device', 'fastener', 'revision', 'drawing', 'item', 'ref', 'layer_count',
  'material', 'entry', 'middle', 'exit', 'thickness_mm', 'entry_mm', 'middle_mm', 'exit_mm', 'total_mm',
] as const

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
  total_mm: text,
  group_by: {
    ...text, enum: groups,
    description: 'Default document. Use row only for explicit condition details. For distinct values choose the requested field. material and thickness_mm cover all layer positions. A filter alone never selects grouping.',
  },
  offset: { type: 'integer' }, page_size: { type: 'integer', description: '1–10 documents, rows or distinct values per page.' },
} as const

export type PcdRequest = InferArgs<typeof PCD_PARAMETERS>

const rows = { type: 'array', items: { type: 'object', additionalProperties: true }, required: true } as const
export const PCD_RESULT = {
  type: 'object', additionalProperties: false, properties: {
    indexed_documents: count, incomplete_documents: count, issues: rows,
    document_count: count, row_count: count, group_by: { ...text, enum: groups, required: true }, result_count: count, hits: rows,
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
  if (input.group_by !== undefined && !groups.includes(input.group_by)) return 'Unknown PCD grouping.'
}

function isRowNumber(value: unknown): value is number {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 1 && value <= 999
}

function isDocumentRow(value: unknown): value is { row_no: number, outside_range: boolean } {
  return !!value && typeof value === 'object' && 'row_no' in value && isRowNumber(value.row_no)
    && 'outside_range' in value && typeof value.outside_range === 'boolean'
}

/** Reject mismatched responses before exposing rows to a model or to stdout. */
export function checkedPcdResponse(value: unknown, request: PcdRequest): PcdResponse {
  const data = value as PcdResponse
  if (!Array.isArray(data?.hits) || !Array.isArray(data.issues) || data.hits.length > (request.page_size ?? 10)
    || data.group_by !== (request.group_by ?? 'document')
    || ![data.indexed_documents, data.incomplete_documents, data.document_count, data.row_count, data.result_count].every(n => Number.isInteger(n) && n >= 0)
    || (data.next_offset !== null && !Number.isInteger(data.next_offset))
    || data.hits.some(hit => typeof hit?.source_id !== 'string' || !request.source_ids.includes(hit.source_id)
      || typeof hit.filename !== 'string' || typeof hit.simulated !== 'boolean')) {
    throw new Error('dsh-kg: invalid scoped search response')
  }
  // The model receives one link per result. Never forward raw cells or nested
  // links. Only the host may issue session-bound links for a validated row.
  const hits = data.hits.map(hit => {
    const item = Object.fromEntries(Object.entries(hit).filter(([key]) => !['raw', 'bbox', 'citation_href', 'rows'].includes(key)))
    if (data.group_by === 'document') {
      const rows = hit.rows
      if (!Array.isArray(rows) || !rows.length || !rows.every(isDocumentRow)) {
        throw new Error('dsh-kg: invalid PCD document rows')
      }
      return {
        ...item, row_no: rows[0]!.row_no, row_numbers: rows.map(row => row.row_no),
        outside_range_rows: rows.filter(row => row.outside_range).map(row => row.row_no),
      }
    }
    if (!isRowNumber(hit.row_no) || (data.group_by !== 'row' && (typeof hit.value !== 'string'
      || !Number.isInteger(hit.document_count) || !Number.isInteger(hit.row_count)))) {
      throw new Error('dsh-kg: invalid PCD result')
    }
    return item
  })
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
      || !isRowNumber(row_no)) return hit
    const href = await link({ sourceId: source_id, documentId: document_id, filename, revision: index_id, pcdRow: row_no })
    return href ? { ...hit, citation_href: href } : hit
  }))
  return { ...data, hits }
}
