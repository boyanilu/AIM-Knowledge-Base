import type { FileSystem } from '@deepseek-ai/dsh-fs'
import { defineTool } from '@deepseek-ai/dsh-tools'
import {
  exportKnowledgeBundle,
  importKnowledgeBundle,
  type KnowledgeBundleWorkflowOptions,
} from '../local/bundle.js'
import { jsonRender, localInputError, localOperation, type ConnectionManager } from './local.js'

const MAX_BUNDLE_BYTES = 2_147_483_647

const EXPORT_OUTPUT = {
  type: 'object', additionalProperties: false, properties: {
    transferId: { type: 'string', required: true },
    sourceCount: { type: 'integer', required: true },
    fileSize: { type: 'integer', required: true },
    outputPath: { type: 'string', required: true },
  },
} as const

const IMPORT_OUTPUT = {
  type: 'object', additionalProperties: false, properties: {
    transferId: { type: 'string', required: true },
    importedSources: {
      type: 'array', required: true, items: {
        type: 'object', additionalProperties: false, properties: {
          id: { type: 'string', required: true }, name: { type: 'string' },
        },
      },
    },
  },
} as const

function basename(path: string): string {
  return path.split(/[\\/]/).at(-1) ?? path
}

export function createKnowledgeBundleTools(
  manager: ConnectionManager,
  fs: FileSystem,
  options: Pick<KnowledgeBundleWorkflowOptions, 'pollIntervalMs'> = {},
) {
  const exportTool = defineTool({
    name: 'sag_export_knowledge_bundle',
    description: 'Export selected knowledge sources or all sources to a local Zip knowledge bundle, waiting for the transfer to finish.',
    parameters: {
      source_ids: { type: 'array', items: { type: 'string' }, description: 'Source ids to export. Required unless all_sources is true.' },
      all_sources: { type: 'boolean', description: 'Export every source. Defaults to false and cannot be combined with source_ids.' },
      include_originals: { type: 'boolean', description: 'Include original documents and images. Defaults to true.' },
      include_vectors: { type: 'boolean', description: 'Include vector data. Defaults to true.' },
      output_path: { type: 'string', required: true, description: 'Full local path of the Zip archive to create.' },
    },
    output: { schema: EXPORT_OUTPUT, render: (_args, value) => jsonRender(value) },
    async execute(args, exec) {
      return localOperation(manager, exec.signal, async connection => {
        const target = await fs.resolve(args.output_path, { signal: exec.signal })
        return exportKnowledgeBundle(connection.gateway, {
          ...(args.source_ids === undefined ? {} : { sourceIds: args.source_ids }),
          allSources: args.all_sources ?? false,
          includeOriginals: args.include_originals ?? true,
          includeVectors: args.include_vectors ?? true,
        }, fs.processPath(target), exec.signal, options)
      })
    },
    presentCall: args => ({
      card: 'generic', title: 'Export knowledge bundle', kind: 'edit', rawInput: args.output_path,
      locations: [{ path: args.output_path }],
    }),
  })

  const importTool = defineTool({
    name: 'sag_import_knowledge_bundle',
    description: 'Upload a local Zip knowledge bundle, resolve conflicts with the requested action, and return successfully imported sources.',
    parameters: {
      package_path: { type: 'string', required: true, description: 'Full local path of the Zip knowledge bundle to import.' },
      action: { type: 'string', enum: ['create_new', 'overwrite'], description: 'Conflict strategy. Defaults to create_new.' },
    },
    output: { schema: IMPORT_OUTPUT, render: (_args, value) => jsonRender(value) },
    async execute(args, exec) {
      return localOperation(manager, exec.signal, async connection => {
        const target = await fs.resolve(args.package_path, { signal: exec.signal })
        const info = await fs.stat(target, exec.signal)
        if (info?.type !== 'file') localInputError('sag_import_knowledge_bundle 只能导入普通 Zip 文件。')
        const bytes = await fs.readBytes(target, exec.signal, MAX_BUNDLE_BYTES)
        return importKnowledgeBundle(
          connection.gateway,
          bytes,
          basename(target.displayPath),
          args.action ?? 'create_new',
          exec.signal,
          options,
        )
      })
    },
    presentCall: args => ({
      card: 'generic', title: 'Import knowledge bundle', kind: 'edit', rawInput: args.package_path,
      locations: [{ path: args.package_path }],
    }),
  })

  return [exportTool, importTool] as const
}
