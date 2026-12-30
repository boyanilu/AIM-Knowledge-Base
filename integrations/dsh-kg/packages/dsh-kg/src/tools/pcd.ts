import { defineTool } from '@deepseek-ai/dsh-tools'
import type { ResolvedLocalConfig } from '../config.js'
import type { LinkCitation } from '../local/citations.js'
import { PCD_PARAMETERS, PCD_RESULT, pcdInputError, publicPcdResult, type PcdResponse } from '../local/pcd.js'
import { localInputError, localOperation, requireToolCapability, type ConnectionManager } from './local.js'

function renderPage(result: PcdResponse) {
  // Totals come from the exact query, never a count of distinct names in the sample.
  const unit = result.group_by === 'document' ? '份文件' : result.group_by === 'row' ? '行' : '个取值'
  const values = result.group_by === 'document' || result.group_by === 'row' ? '' : `共 ${result.result_count} 个不同取值。`
  const summary = result.indexed_documents
    ? `共命中 ${result.document_count} 份文件、${result.row_count} 行工况。${values}本页显示 ${result.hits.length} ${unit}。`
    : '所选信源没有已建索引的 PCD 文件，无法判断是否命中。'
  const fileField = ['device', 'fastener', 'revision', 'drawing', 'item', 'ref'].includes(result.group_by)
  // A link can point to a row without making a file-level value specific to that row.
  const hits = fileField ? result.hits.map(hit => ({ ...hit, row_no: undefined, outside_range: undefined })) : result.hits
  const note = [
    fileField ? '文件级参数只标文件和页码，不标工况行号。' : '文件汇总 row_numbers，参数值仅举一条命中示例。',
    result.hits.some(hit => hit.citation_href) ? '每项使用自己的 [原页](citation_href) 链接。' : '',
    '默认只答一页。',
  ].join('')
  return [{ type: 'text' as const, text: JSON.stringify({ summary, ...result, hits, note }) }]
}

/** Read-only exact search. No implicit scope, approximate fallback or index mutation. */
export function createPcdTool(manager: ConnectionManager, config: ResolvedLocalConfig, cite?: LinkCitation) {
  return defineTool({
    name: 'kg_search_pcd',
    description: 'Search PCD documents by default. Use group_by=row for requested condition details or a field name for distinct parameter values. Match all filters on the same ordered row. Preserve codes, leading zeros and decimal millimetres as strings. Totals cover all pages. Link each item using its citation_href. A referenced code does not establish the text of a standard.',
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
    presentCall: () => ({ card: 'generic', title: 'Search PCDs', kind: 'read' }),
  })
}
