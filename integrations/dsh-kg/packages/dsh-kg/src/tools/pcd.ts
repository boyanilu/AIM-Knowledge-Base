import { defineTool } from '@deepseek-ai/dsh-tools'
import type { ResolvedLocalConfig } from '../config.js'
import type { LinkCitation } from '../local/citations.js'
import { PCD_PARAMETERS, PCD_RESULT, pcdInputError, publicPcdResult, type PcdResponse } from '../local/pcd.js'
import { localInputError, localOperation, requireToolCapability, type ConnectionManager } from './local.js'

function renderPage(result: PcdResponse) {
  // Totals come from the exact query, never a count of distinct names in the sample.
  const summary = result.indexed_documents
    ? `共命中 ${result.document_count} 份文件、${result.row_count} 行工况。本页显示 ${result.hits.length} 行。`
    : '所选信源没有已建索引的 PCD 文件，无法判断是否命中。'
  const note = result.hits.some(hit => hit.citation_href)
    ? '默认直接回答总数和本页示例，逐行使用 [第 N 行](citation_href) 链接原页。同一文件可跨页，不推算剩余文件数。只有明确要求更多结果时才翻页。'
    : undefined
  return [{ type: 'text' as const, text: JSON.stringify({ summary, ...result, note }) }]
}

/** Read-only exact search. No implicit scope, approximate fallback or index mutation. */
export function createPcdTool(manager: ConnectionManager, config: ResolvedLocalConfig, cite?: LinkCitation) {
  return defineTool({
    name: 'kg_search_pcd',
    description: 'Match all specified identifiers, ordered materials and thicknesses on the same PCD row. Preserve codes, leading zeros and decimal millimetres as strings. Totals cover all pages. Stop after one page unless the user explicitly requests more. Link each reported row with its exact citation_href. A referenced code does not establish the text of a standard.',
    parameters: PCD_PARAMETERS,
    output: { schema: PCD_RESULT, render: (_args, value) => renderPage(value as PcdResponse) },
    isConcurrencySafe: () => true,
    timeoutMs: config.requestTimeoutMs,
    execute(args, exec) {
      return localOperation(manager, exec.signal, async connection => {
        requireToolCapability(connection, 'kg_search_pcd')
        const error = pcdInputError(args)
        if (error) localInputError(error)
        const result = await connection.gateway.searchPcd(args, exec.signal)
        return publicPcdResult(result, async ({ sourceId, ...citation }) => {
          const fields = await cite?.(connection, exec.agent?.id, { sourceId, citation })
          return fields?.citationHref
        })
      })
    },
    presentCall: () => ({ card: 'generic', title: 'Search PCD conditions', kind: 'read' }),
  })
}
