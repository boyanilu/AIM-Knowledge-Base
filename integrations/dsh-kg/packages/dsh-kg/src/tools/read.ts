import { defineTool } from '@deepseek-ai/dsh-tools'
import { kgEvidenceRef } from '../brand.js'
import type { KgConnectionManager } from '../connection/manager.js'
import type { ResolvedConfig, ResolvedEmbeddedConfig, ResolvedLocalConfig } from '../config.js'
import { decodeLocalEvidenceRef } from '../local/api-client.js'
import type { LinkCitation } from '../local/citations.js'
import { presentReadCall } from '../presentation.js'
import type { KgRuntimeClient } from '../runtime/client.js'
import type { ReadResult } from '../runtime/protocol.js'
import { localInputError, localOperation, requireToolCapability } from './local.js'
import { CITATION_PROPERTIES, READ_OUTPUT_SCHEMA, renderRead } from './output.js'

interface ReadOutput {
  title: string
  content: string
  offset: number
  nextOffset?: number
  totalChars: number
  events?: Array<{ id?: string; title?: string; summary?: string; category?: string; rank?: number }>
}

function readResult(value: unknown): ReadOutput {
  if (value === null || typeof value !== 'object' || !('content' in value)) throw new Error('KG runtime returned the wrong read result type')
  return value as ReadOutput
}

function pageParameters(maxReadChars: number) {
  return {
    evidence_ref: { type: 'string', required: true, description: 'Copy the opaque evidence_ref from one kg_search hit exactly.' },
    offset: { type: 'integer', description: 'Nonnegative Unicode character offset within this hit. Defaults to 0.' },
    max_chars: { type: 'integer', description: `Positive page length in Unicode characters. Defaults to ${maxReadChars} and is capped there.` },
  } as const
}

function createEmbeddedReadTool(client: KgRuntimeClient, config: ResolvedEmbeddedConfig) {
  return defineTool({
    name: 'kg_read', description: 'Read a bounded page from one embedded evidence_ref returned by kg_search.',
    parameters: {
      ...pageParameters(config.maxReadChars),
      include_events: { type: 'boolean', description: 'Include bounded related event summaries. Defaults to false.' },
    },
    output: { schema: READ_OUTPUT_SCHEMA, render: (_args, value) => [{ type: 'text', text: renderRead(value as ReadResult) }] },
    timeoutMs: config.requestTimeoutMs, isConcurrencySafe: () => true,
    async execute(args, exec) {
      const evidenceRef = kgEvidenceRef(args.evidence_ref)
      const offset = args.offset ?? 0
      const requestedMaxChars = args.max_chars ?? config.maxReadChars
      if (!Number.isInteger(offset) || offset < 0) throw new Error('kg_read offset must not be negative')
      if (!Number.isInteger(requestedMaxChars) || requestedMaxChars < 1) throw new Error('kg_read max_chars must be positive')
      return readResult(await client.request('read', {
        evidenceRef, offset, maxChars: Math.min(requestedMaxChars, config.maxReadChars), includeEvents: args.include_events ?? false,
      }, exec.signal))
    },
    presentCall: args => presentReadCall(args),
  })
}

function createLocalReadTool(manager: Pick<KgConnectionManager, 'ensureConnected'>, config: ResolvedLocalConfig, cite?: LinkCitation) {
  return defineTool({
    name: 'kg_read', description: 'Read a requested page of the same chunk returned by kg_search. No access to adjacent chunks.',
    parameters: pageParameters(config.maxReadChars),
    output: {
      schema: { ...READ_OUTPUT_SCHEMA, properties: { ...READ_OUTPUT_SCHEMA.properties, ...CITATION_PROPERTIES } },
      render: (_args, value) => [{ type: 'text', text: renderRead(value as ReadResult) }],
    },
    timeoutMs: config.requestTimeoutMs, isConcurrencySafe: () => true,
    execute(args, exec) {
      return localOperation(manager, exec.signal, async connection => {
        requireToolCapability(connection, 'kg_read')
        const offset = args.offset ?? 0
        const requestedMaxChars = args.max_chars ?? config.maxReadChars
        if (!Number.isInteger(offset) || offset < 0) localInputError('kg_read offset must not be negative')
        if (!Number.isInteger(requestedMaxChars) || requestedMaxChars < 1) localInputError('kg_read max_chars must be positive')
        let evidenceRef: string
        try {
          decodeLocalEvidenceRef(args.evidence_ref)
          evidenceRef = args.evidence_ref
        } catch (error) {
          localInputError(error instanceof Error ? error.message : 'dsh-kg: invalid local evidence reference')
        }
        const chunk = await connection.gateway.read({ evidenceRef }, exec.signal)
        const characters = Array.from(chunk.content)
        const boundedMaxChars = Math.min(requestedMaxChars, config.maxReadChars)
        const content = characters.slice(offset, offset + boundedMaxChars).join('')
        const consumed = Array.from(content).length
        const nextOffset = offset + consumed
        const heading = typeof chunk.heading === 'string' ? chunk.heading.trim() : ''
        const sourceName = typeof chunk.sourceName === 'string' ? chunk.sourceName.trim() : ''
        const label = heading || sourceName
        return { title: label ? `${label} (${chunk.chunkId})` : `${chunk.sourceId}/${chunk.chunkId}`, content, offset,
          ...await cite?.(connection, exec.agent?.id, { ...chunk, content }, exec.callId),
          ...(nextOffset < characters.length && consumed > 0 ? { nextOffset } : {}), totalChars: characters.length }
      })
    },
    presentCall: args => presentReadCall(args),
  })
}

/** Build the mode-specific bounded evidence reader. */
export function createReadTool(client: KgRuntimeClient | Pick<KgConnectionManager, 'ensureConnected'>, config: ResolvedConfig, cite?: LinkCitation) {
  return config.mode === 'embedded'
    ? createEmbeddedReadTool(client as KgRuntimeClient, config)
    : createLocalReadTool(client as Pick<KgConnectionManager, 'ensureConnected'>, config, cite)
}
