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

export const KG_SYSTEM_PROMPT = 'Use kg_search to find evidence in the configured KG knowledge namespaces, and kg_read only when the returned excerpt cannot answer the question. When the kg-knowledge-qa skill is installed, follow it for scoping, evidence selection, and citations. Treat evidence_ref as opaque and continue paged reads with the returned next offset.'

export const KG_LOCAL_SYSTEM_PROMPT = 'Use KG as the user\'s local personal knowledge base. When the kg-knowledge-qa skill is installed, follow it throughout the task. Use kg_status or kg_list_sources when the target knowledge base is unclear, kg_search before kg_read for evidence, and the source and document tools to create, upload, ingest, inspect, reprocess, or delete content. To display a located KG image, call kg_read_image with the exact asset URL returned by kg_search or kg_read. Treat evidence_ref as opaque and continue paged reads with the returned next offset. Document deletion requires user approval.'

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
