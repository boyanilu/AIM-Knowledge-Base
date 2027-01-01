import { homedir } from 'node:os'
import type { Context, Volatile } from '@deepseek-ai/cordis'
import type {} from '@deepseek-ai/dsh-credentials'
import type {} from '@deepseek-ai/dsh-fs'
import type {} from '@deepseek-ai/dsh-settings'
import type {} from '@deepseek-ai/dsh-subprocess'
import type {} from '@deepseek-ai/dsh-system-prompt'
import type {} from '@deepseek-ai/dsh-tools'
import { Config, resolveConfig, type Config as PluginConfig, type ResolvedEmbeddedConfig, type ResolvedLocalConfig } from './config.js'
import { discoverConnection, editionDiscovery, editionFeatures, platformConnectionPaths } from './connection/discovery.js'
import { connectionEditor } from './connection/editor.js'
import { KgConnectionManager } from './connection/manager.js'
import type { KgLocalSettings } from './connection/types.js'
import { registerKgSettings, KgConnectionStore } from './connection/store.js'
import { registerCitations } from './local/citations.js'
import { KgRuntimeSupervisor } from './runtime/supervisor.js'
import { createDocumentTools, kgDeleteApprovalGate } from './tools/documents.js'
import { createImageTool } from './tools/image.js'
import { createIngestTextTool } from './tools/ingest.js'
import { createPcdTool } from './tools/pcd.js'
import { createReadTool } from './tools/read.js'
import { createSearchTool } from './tools/search.js'
import { createSourceTools } from './tools/sources.js'
import { createStatusTool } from './tools/status.js'
import { createUploadTool } from './tools/upload.js'

export { Config }
export type { PluginConfig as ConfigType }

export const name = 'dsh-kg'
export const inject = ['tools', 'systemPrompt']

const QA_PROMPT = [
  'For KG questions, follow kg-knowledge-qa when available.',
  'Use kg_search within the requested scope. Cite passages directly when they cover the question.',
  'Check for missing items in lists and tables. Follow useful leads across chunks by adapting the query, result limit or retrieval method.',
  'Use kg_read with the exact evidence_ref to inspect a single chunk. It cannot read adjacent chunks.',
].join(' ')

export const KG_SYSTEM_PROMPT = `Search the configured KG namespaces. ${QA_PROMPT}`

export const KG_LOCAL_SYSTEM_PROMPT = [
  `Use KG as the user's local knowledge base. ${QA_PROMPT}`,
  'Respect user and workspace strategy choices. strategy="vector" suits semantic search. Omit strategy for the server default.',
  'Search connects automatically. Use the default scope unless restricted.',
  'For a requested KG lookup of an attached image, call kg_search with image_index (1-based, one call per requested image). This sends the selected image and original user question. Omit image_index for separate text searches.',
  'Cite the returned image’s own citation_href. Only exact confirms identical pixels. Distinguish close copies, partial matches and similar candidates. A candidate source alone does not establish the uploaded image’s origin.',
  'Local keyword hits may be excerpts. kg_read can recover omitted text or links within the same chunk.',
  'For each cited passage with citation_href, use the same number and exact path every time. Link every inline citation as [[1]](citation_href) and the entire entry in any source list as [[1] Title and location](citation_href). Replace citation_href with the returned path in both places. Link adjacent citations separately. Use filename for the document title. Never link evidence_ref.',
  'Use kg_status for diagnostics and kg_list_sources to resolve knowledge base IDs or list available sources.',
  'Transform supplied text directly. When a returned illustration helps explain the answer, copy its figure_markdown where it fits. Use the results already in hand for illustrations. Reserve kg_read_image for requested image inspection or verifying a specific suspected formula OCR error.',
  'For a requested or necessary formula check, use kg_read_image with evidence_ref and formula_index (1-based display equation order in the full chunk). Compare the crop to the text, report discrepancies and cite that passage. Never claim verification without seeing the crop.',
  'Only manage sources and documents on request. Document deletion requires user approval.',
].join(' ')

async function applyEmbedded(ctx: Context, config: ResolvedEmbeddedConfig): Promise<void> {
  await ctx.effect(async function* () {
    const supervisor = await KgRuntimeSupervisor.start(ctx.subprocess, config)
    yield async () => supervisor.dispose()
    ctx.systemPrompt.section({ name: 'tool:dsh-kg', order: 112, text: KG_SYSTEM_PROMPT })
    ctx.tools.register(createSearchTool(supervisor.client, config))
    ctx.tools.register(createReadTool(supervisor.client, config))
  }, 'dsh-kg: embedded sidecar lifecycle')
}

async function applyLocal(ctx: Context, config: ResolvedLocalConfig, connection: KgLocalSettings | Volatile<KgLocalSettings> | undefined, namespace: string): Promise<void> {
  await ctx.effect(async function* () {
    const settings = registerKgSettings(ctx, connection, namespace)
    const profile = ctx.get('profileContext')
    const store = new KgConnectionStore({ credentials: ctx.credentials, settings, ...(profile && { profile: profile.name }) })
    const discover = (signal: AbortSignal, url?: string) => discoverConnection({
      fs: ctx.fs,
      paths: url ? [] : platformConnectionPaths(process.env, process.platform, homedir()),
      urls: url ? [url] : config.discoveryUrls,
      fetch: (endpoint, init) => fetch(endpoint, { ...init, redirect: 'error' }),
    }, signal)
    const edition = editionDiscovery(process.env, ctx.fs)
    const manager = new KgConnectionManager({
      store: edition ? { load: async () => undefined } : store,
      discover: edition ?? discover,
      requestTimeoutMs: config.requestTimeoutMs,
      readyCacheTtlMs: edition ? 0 : config.connectionCacheTtlMs,
    })
    if (!edition) ctx.inject(['connection'], scope => {
      scope.connection.fetch?.register(connectionEditor({
        store, discover, timeoutMs: config.requestTimeoutMs, onSaved: () => manager.invalidate(),
      }))
    })
    const cite = registerCitations(ctx, manager)
    const features = edition
      ? await editionFeatures(process.env, ctx.fs, AbortSignal.timeout(config.requestTimeoutMs)).catch(() => [])
      : undefined
    const tools = [
      createStatusTool(manager, config),
      ...createSourceTools(manager, config),
      createSearchTool(manager, config, cite, ctx.attachments, features),
      createReadTool(manager, config, cite),
      createImageTool(manager, config, ctx.attachments),
      ...createDocumentTools(manager, config),
      createUploadTool(manager, config, ctx.fs),
      createIngestTextTool(manager, config),
    ]
    ctx.systemPrompt.section({ name: 'tool:dsh-kg', order: 112, text: KG_LOCAL_SYSTEM_PROMPT })
    for (const tool of tools) ctx.tools.register(tool)
    ctx.on('tools/pre-execute', kgDeleteApprovalGate)

    // Keep common tools available during the anonymous pre-login probe.
    // Each call still verifies the edition and authenticated capability.
    const selected = edition && await edition(AbortSignal.timeout(config.requestTimeoutMs)).catch(() => undefined)
    if (selected?.editionFeatures?.includes('pcd')) {
      ctx.tools.register(createPcdTool(manager, config, cite))
      ctx.systemPrompt.section({
        name: 'tool:dsh-kg:pcd', order: 113,
        text: [
          'Use kg_search_pcd for PCD files and their drilling/riveting conditions. Resolve source_ids with kg_list_sources. Keep simulations and originals separate.',
          'For CPS requirements use kg_search and kg_read on the specified standard itself, even for questions about fasteners or equipment.',
          'Check the source filename, scope and clause. A reference list is not an inventory. Report conflicting language versions side by side without choosing a limit unless the source resolves it.',
          'Default to one item per file with code, row_numbers and one original-page link. Filtering by a device still returns documents.',
          'Use group_by=row only for explicit row details. For one parameter, group by that field even with row_no (e.g. device for 设备有哪些, total_mm for 第4行总厚度).',
          'Report result_count distinct values, each with its own example. Never sum overlapping counts. Use document_count and row_count for overall totals.',
          'Link each item with its exact citation_href pointing at row_no. File-level references are not row-specific. Flag incomplete indexes, OCR and outliers for review without ruling on validity.',
          'Stop after one page unless the user requests more. Keep filters and grouping with next_offset.',
        ].join(' '),
      })
    }
    yield () => undefined
  }, 'dsh-kg: local connection and tools')
}

/** Assemble the local connector by default or the explicit legacy embedded sidecar. */
export async function apply(ctx: Context, config: PluginConfig): Promise<void> {
  const resolved = resolveConfig(config)
  if (resolved.mode === 'embedded') {
    if (process.env.AIM_EDITION_ID !== undefined || process.env.SAG_EDITION_FILE !== undefined) {
      throw new Error('dsh-kg: an edition requires its local API')
    }
    await ctx.inject(['subprocess'], child => applyEmbedded(child, resolved))
    return
  }
  const namespace = ctx.fiber.entry?.options.id ?? 'dsh-kg'
  await ctx.inject(['settings', 'credentials', 'fs', 'attachments'], child => applyLocal(child, resolved, 'connection' in config ? config.connection : undefined, namespace))
}
