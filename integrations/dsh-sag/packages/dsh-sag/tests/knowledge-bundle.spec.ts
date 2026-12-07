import { mkdtemp, readFile, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import type { FileSystem } from '@deepseek-ai/dsh-fs'
import { validateJsonSchemaValue, type JsonValue, type ToolRunContext } from '@deepseek-ai/dsh-tools'
import { describe, expect, it, vi } from 'vitest'
import type { SagConnectionDescriptor } from '../src/connection/types.ts'
import {
  defaultKnowledgeBundleFilename,
  exportKnowledgeBundle,
  importKnowledgeBundle,
} from '../src/local/bundle.ts'
import type { SagGateway } from '../src/local/gateway.ts'
import { createKnowledgeBundleTools } from '../src/tools/bundle.ts'
import type { ConnectionManager } from '../src/tools/local.ts'

const zipBytes = Uint8Array.from([80, 75, 3, 4, 1, 2, 3, 4])
const exec = { signal: new AbortController().signal } as unknown as ToolRunContext
const descriptor: SagConnectionDescriptor = {
  schemaVersion: 1,
  name: 'Local',
  apiUrl: 'http://127.0.0.1:8000/api/v1',
  mcpUrl: 'http://127.0.0.1:8000/mcp/',
  accessToken: 'secret-token',
}

function gateway() {
  return {
    listSources: vi.fn(async () => [{ id: 'source-1', name: 'One' }, { id: 'source-2', name: 'Two' }]),
    exportKnowledgeBundle: vi.fn(async () => ({ transferId: 'export-1', status: 'queued' })),
    getBundleTransfer: vi.fn(async () => ({ id: 'export-1', status: 'ready', progress: 1, sourceCount: 2 })),
    downloadBundleArtifact: vi.fn(async () => Uint8Array.from(zipBytes).buffer),
    uploadBundlePackage: vi.fn(async () => ({ transferId: 'import-1', status: 'queued', manifest: { sources: [] } })),
    decideBundleImport: vi.fn(async () => ({ id: 'import-1', status: 'running', progress: 50 })),
  }
}

function managerWith(connectionGateway: ReturnType<typeof gateway>): ConnectionManager {
  return {
    ensureConnected: vi.fn(async () => ({
      status: 'ready', health: true, ready: true, sourceCount: 2,
      descriptor, gateway: connectionGateway as unknown as SagGateway,
      capabilities: { schemaVersion: 1, capabilities: [] },
    })),
  } as unknown as ConnectionManager
}

function localFs(): FileSystem {
  return {
    async resolve(path: string) { return { targetKey: path, displayPath: path } },
    processPath(target: { displayPath: string }) { return target.displayPath },
    async stat(target: { displayPath: string }) {
      const bytes = await readFile(target.displayPath)
      return { type: 'file', size: bytes.length }
    },
    async readBytes(target: { displayPath: string }) { return readFile(target.displayPath) },
  } as unknown as FileSystem
}

describe('knowledge-bundle workflows', () => {
  it('creates a timestamped archive name without product identifiers', () => {
    const filename = defaultKnowledgeBundleFilename(new Date('2026-12-07T14:05:06.007Z'))
    expect(filename).toBe('knowledge-bundle-2026-12-07T14-05-06-007Z.zip')
    expect(filename).not.toMatch(/sag/i)
  })

  it('polls export to completion, downloads the artifact, and writes exact bytes', async () => {
    const directory = await mkdtemp(join(tmpdir(), 'knowledge-bundle-export-'))
    const outputPath = join(directory, 'bundle.zip')
    const api = gateway()
    api.getBundleTransfer
      .mockResolvedValueOnce({ id: 'export-1', status: 'exporting', progress: 0.25 })
      .mockResolvedValueOnce({ id: 'export-1', status: 'ready', progress: 1, sourceCount: 2 })
    const progress: number[] = []

    const result = await exportKnowledgeBundle(api as unknown as SagGateway, { allSources: true }, outputPath, exec.signal, {
      pollIntervalMs: 0,
      onProgress: transfer => progress.push(transfer.progress),
    })

    expect(result).toEqual({ transferId: 'export-1', sourceCount: 2, fileSize: zipBytes.length, outputPath })
    expect(new Uint8Array(await readFile(outputPath))).toEqual(zipBytes)
    expect(progress).toEqual([0.25, 1])
    expect(api.exportKnowledgeBundle).toHaveBeenCalledWith({
      allSources: true, includeOriginals: true, includeVectors: true,
    }, exec.signal)
    expect(api.downloadBundleArtifact).toHaveBeenCalledWith('export-1', exec.signal)
  })

  it('uses the selected source count when the transfer omits summary metadata', async () => {
    const directory = await mkdtemp(join(tmpdir(), 'knowledge-bundle-count-'))
    const api = gateway()
    api.getBundleTransfer.mockResolvedValue({ id: 'export-1', status: 'succeeded', progress: 1 })

    await expect(exportKnowledgeBundle(api as unknown as SagGateway, {
      sourceIds: ['source-1', 'source-2'],
    }, join(directory, 'bundle.zip'), exec.signal, { pollIntervalMs: 0 })).resolves.toMatchObject({ sourceCount: 2 })
    expect(api.listSources).not.toHaveBeenCalled()
  })

  it('submits one import conflict decision and returns the imported sources', async () => {
    const api = gateway()
    api.getBundleTransfer
      .mockResolvedValueOnce({ id: 'import-1', status: 'decision_required', progress: 0.2, decisionToken: 'decision-secret' })
      .mockResolvedValueOnce({
        id: 'import-1', status: 'ready', progress: 1,
        importedSources: [{ id: 'new-1', name: 'Imported' }, { id: 'new-2' }],
      })

    const result = await importKnowledgeBundle(api as unknown as SagGateway, zipBytes, 'knowledge-bundle.zip', 'overwrite', exec.signal, {
      pollIntervalMs: 0,
    })

    expect(result).toEqual({
      transferId: 'import-1',
      importedSources: [{ id: 'new-1', name: 'Imported' }, { id: 'new-2' }],
    })
    expect(api.uploadBundlePackage).toHaveBeenCalledWith(zipBytes, 'knowledge-bundle.zip', exec.signal)
    expect(api.decideBundleImport).toHaveBeenCalledExactlyOnceWith('import-1', 'overwrite', 'decision-secret', exec.signal)
  })

  it('fails without downloading or writing when export reaches a failed state', async () => {
    const directory = await mkdtemp(join(tmpdir(), 'knowledge-bundle-failed-'))
    const outputPath = join(directory, 'bundle.zip')
    const api = gateway()
    api.getBundleTransfer.mockResolvedValue({ id: 'export-1', status: 'failed', progress: 60, error: 'storage unavailable' })

    await expect(exportKnowledgeBundle(api as unknown as SagGateway, {
      sourceIds: ['source-1'],
    }, outputPath, exec.signal, { pollIntervalMs: 0 })).rejects.toThrow(/storage unavailable/)
    expect(api.downloadBundleArtifact).not.toHaveBeenCalled()
    await expect(readFile(outputPath)).rejects.toThrow()
  })

  it('stops polling with the caller cancellation reason', async () => {
    const api = gateway()
    api.getBundleTransfer.mockResolvedValue({ id: 'export-1', status: 'running', progress: 10 })
    const controller = new AbortController()
    const reason = new Error('caller cancelled')

    await expect(exportKnowledgeBundle(api as unknown as SagGateway, {
      sourceIds: ['source-1'],
    }, join(await mkdtemp(join(tmpdir(), 'knowledge-bundle-cancel-')), 'bundle.zip'), controller.signal, {
      pollIntervalMs: 1_000,
      onProgress: () => controller.abort(reason),
    })).rejects.toBe(reason)
    expect(api.getBundleTransfer).toHaveBeenCalledOnce()
  })
})

describe('knowledge-bundle tools', () => {
  it('registers model tools with strict parameters and executes export defaults', async () => {
    const directory = await mkdtemp(join(tmpdir(), 'knowledge-bundle-tool-export-'))
    const outputPath = join(directory, 'bundle.zip')
    const api = gateway()
    api.getBundleTransfer.mockResolvedValue({ id: 'export-1', status: 'ready', progress: 1, sourceCount: 1 })
    const [exportTool] = createKnowledgeBundleTools(managerWith(api), localFs(), { pollIntervalMs: 0 })

    const result = await exportTool.execute({
      source_ids: ['source-1'], output_path: outputPath,
    }, exec)

    expect(exportTool.name).toBe('sag_export_knowledge_bundle')
    expect(Object.keys(exportTool.parameters.properties)).toEqual([
      'source_ids', 'all_sources', 'include_originals', 'include_vectors', 'output_path',
    ])
    expect(api.exportKnowledgeBundle).toHaveBeenCalledWith({
      sourceIds: ['source-1'], allSources: false, includeOriginals: true, includeVectors: true,
    }, exec.signal)
    expect(result).toEqual({ transferId: 'export-1', sourceCount: 1, fileSize: zipBytes.length, outputPath })
    expect(validateJsonSchemaValue(exportTool.output.schema, result)).toEqual([])
    expect(exportTool.output.render({ source_ids: ['source-1'], output_path: outputPath }, result as JsonValue)[0]).toMatchObject({ type: 'text' })
  })

  it('reads a local Zip through dsh FS and imports with create_new by default', async () => {
    const directory = await mkdtemp(join(tmpdir(), 'knowledge-bundle-tool-import-'))
    const packagePath = join(directory, 'knowledge-bundle.zip')
    await writeFile(packagePath, zipBytes)
    const api = gateway()
    api.getBundleTransfer
      .mockResolvedValueOnce({ id: 'import-1', status: 'decision_required', progress: 0.2, decisionToken: 'decision-secret' })
      .mockResolvedValueOnce({
        id: 'import-1', status: 'ready', progress: 1, importedSources: [{ id: 'new-1', name: 'Imported' }],
      })
    const [, importTool] = createKnowledgeBundleTools(managerWith(api), localFs(), { pollIntervalMs: 0 })

    const result = await importTool.execute({ package_path: packagePath }, exec)

    expect(importTool.name).toBe('sag_import_knowledge_bundle')
    expect(Object.keys(importTool.parameters.properties)).toEqual(['package_path', 'action'])
    expect(api.uploadBundlePackage).toHaveBeenCalledWith(expect.any(Uint8Array), 'knowledge-bundle.zip', exec.signal)
    expect(api.decideBundleImport).toHaveBeenCalledExactlyOnceWith('import-1', 'create_new', 'decision-secret', exec.signal)
    expect(result).toEqual({ transferId: 'import-1', importedSources: [{ id: 'new-1', name: 'Imported' }] })
    expect(validateJsonSchemaValue(importTool.output.schema, result)).toEqual([])
  })

  it('rejects ambiguous source selection and invalid Zip bytes before transport', async () => {
    const directory = await mkdtemp(join(tmpdir(), 'knowledge-bundle-validation-'))
    const packagePath = join(directory, 'invalid.zip')
    await writeFile(packagePath, 'not a zip')
    const api = gateway()
    const [exportTool, importTool] = createKnowledgeBundleTools(managerWith(api), localFs(), { pollIntervalMs: 0 })

    await expect(exportTool.execute({ output_path: join(directory, 'out.zip') }, exec)).rejects.toThrow(/source_ids|all_sources/)
    await expect(exportTool.execute({
      source_ids: ['source-1'], all_sources: true, output_path: join(directory, 'out.zip'),
    }, exec)).rejects.toThrow(/source_ids|all_sources/)
    await expect(importTool.execute({ package_path: packagePath }, exec)).rejects.toThrow(/Zip/)
    expect(api.exportKnowledgeBundle).not.toHaveBeenCalled()
    expect(api.uploadBundlePackage).not.toHaveBeenCalled()
  })
})
