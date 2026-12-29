import { defineTool } from '@deepseek-ai/dsh-tools'
import type { ResolvedLocalConfig } from '../config.js'
import { PCD_PARAMETERS, PCD_RESULT, pcdInputError } from '../local/pcd.js'
import { jsonRender, localInputError, localOperation, requireToolCapability, type ConnectionManager } from './local.js'

/** Read-only exact search. No implicit scope, approximate fallback or index mutation. */
export function createPcdTool(manager: ConnectionManager, config: ResolvedLocalConfig) {
  return defineTool({
    name: 'kg_search_pcd',
    description: 'Match all specified identifiers, ordered materials and thicknesses on the same PCD row. Preserve all codes, leading zeros and decimal millimetres as strings. Use next_offset to continue with identical filters. A referenced code does not establish the text of a standard.',
    parameters: PCD_PARAMETERS,
    output: { schema: PCD_RESULT, render: (_args, value) => jsonRender(value) },
    isConcurrencySafe: () => true,
    timeoutMs: config.requestTimeoutMs,
    execute(args, exec) {
      return localOperation(manager, exec.signal, async connection => {
        requireToolCapability(connection, 'kg_search_pcd')
        const error = pcdInputError(args)
        if (error) localInputError(error)
        return connection.gateway.searchPcd(args, exec.signal)
      })
    },
    presentCall: () => ({ card: 'generic', title: 'Search PCD conditions', kind: 'read' }),
  })
}
