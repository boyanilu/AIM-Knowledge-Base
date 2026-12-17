import { homedir } from 'node:os'
import type { Context, Volatile } from '@deepseek-ai/cordis'
import type {} from '@deepseek-ai/dsh-credentials'
import type {} from '@deepseek-ai/dsh-fs'
import type {} from '@deepseek-ai/dsh-settings'
import type {} from '@deepseek-ai/dsh-subprocess'
import type {} from '@deepseek-ai/dsh-system-prompt'
import type {} from '@deepseek-ai/dsh-tools'
import { Config, resolveConfig, type Config as PluginConfig, type ResolvedEmbeddedConfig, type ResolvedLocalConfig } from './config.js'
import { discoverConnection, platformConnectionPaths } from './connection/discovery.js'
import { KgConnectionManager } from './connection/manager.js'
import type { KgLocalSettings } from './connection/types.js'
import { registerKgSettings, KgConnectionStore } from './connection/store.js'
import { KgRuntimeSupervisor } from './runtime/supervisor.js'
import { createDocumentTools, kgDeleteApprovalGate } from './tools/documents.js'
import { createImageTool } from './tools/image.js'
import { createIngestTextTool } from './tools/ingest.js'
import { createReadTool } from './tools/read.js'
import { createSearchTool } from './tools/search.js'
import { createSourceTools } from './tools/sources.js'
import { createStatusTool } from './tools/status.js'
import { createUploadTool } from './tools/upload.js'

export { Config }
export type { PluginConfig as ConfigType }

export const name = 'dsh-kg'
export const inject = ['tools', 'systemPrompt']

const QA_PROMPT = 'For KG questions, follow kg-knowledge-qa when available. '
  + 'Start with kg_search and answer directly from sufficient excerpts.'

export const KG_SYSTEM_PROMPT = `Search the configured KG namespaces. ${QA_PROMPT} Use kg_read only for missing text in a specific hit, copying its opaque evidence_ref exactly.`

export const KG_LOCAL_SYSTEM_PROMPT = [
  `Use KG as the user's local knowledge base. ${QA_PROMPT}`,
  'For ordinary Q&A prefer strategy="vector" unless the user or workspace specifies another strategy or the server default.',
  'Search connects automatically. Use the default scope unless restricted.',
  'Local keyword hits may be excerpts. kg_read can recover omitted text or links within the same chunk. It cannot read adjacent chunks.',
  'Use kg_read only on request, after explicit truncation or when an excerpt lacks a specific detail needed to answer. Copy the exact evidence_ref from the hit.',
  'If the cited facts and given inputs suffice to derive the answer, give it now. Search again only for a specific gap or requested wider coverage.',
  'If an ordinary search finds no relevant hits, retry at most once using an exact identifier from the question or a known alias. Keep the same scope and strategy.',
  'Reserve kg_status for diagnostics and kg_list_sources for explicit scope resolution or inventory.',
  'Transform supplied text directly. To display a located KG image, call kg_read_image with its exact asset URL.',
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
    const store = new KgConnectionStore({ credentials: ctx.credentials, settings })
    const manager = new KgConnectionManager({
      store,
      requestTimeoutMs: config.requestTimeoutMs,
      readyCacheTtlMs: config.connectionCacheTtlMs,
      discover: signal => discoverConnection({
        fs: ctx.fs,
        paths: platformConnectionPaths(process.env, process.platform, homedir()),
        urls: config.discoveryUrls,
        fetch: (url, init) => fetch(url, init),
      }, signal),
    })
    const tools = [
      createStatusTool(manager, config),
      ...createSourceTools(manager, config),
      createSearchTool(manager, config),
      createReadTool(manager, config),
      createImageTool(manager, config, ctx.attachments),
      ...createDocumentTools(manager, config),
      createUploadTool(manager, config, ctx.fs),
      createIngestTextTool(manager, config),
    ]

    ctx.systemPrompt.section({ name: 'tool:dsh-kg', order: 112, text: KG_LOCAL_SYSTEM_PROMPT })
    for (const tool of tools) ctx.tools.register(tool)
    ctx.on('tools/pre-execute', kgDeleteApprovalGate)
    yield () => undefined
  }, 'dsh-kg: local connection and tools')
}

/** Assemble the local connector by default or the explicit legacy embedded sidecar. */
export async function apply(ctx: Context, config: PluginConfig): Promise<void> {
  const resolved = resolveConfig(config)
  if (resolved.mode === 'embedded') {
    await ctx.inject(['subprocess'], child => applyEmbedded(child, resolved))
    return
  }
  const namespace = ctx.fiber.entry?.options.id ?? 'dsh-kg'
  await ctx.inject(['settings', 'credentials', 'fs', 'attachments'], child => applyLocal(child, resolved, 'connection' in config ? config.connection : undefined, namespace))
}
