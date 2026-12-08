import { randomUUID } from 'node:crypto'
import { rename, rm, writeFile } from 'node:fs/promises'
import { basename, dirname, join } from 'node:path'
import type {
  KnowledgeBundleExportRequest,
  KnowledgeBundleImportAction,
  KnowledgeBundleImportedSource,
  KnowledgeBundleTransfer,
} from './api-client.js'
import type { SagGateway } from './gateway.js'

export class KnowledgeBundleError extends Error {
  constructor(message: string) {
    super(message)
    this.name = 'KnowledgeBundleError'
  }
}

export interface KnowledgeBundleWorkflowOptions {
  readonly pollIntervalMs?: number
  readonly onProgress?: (transfer: KnowledgeBundleTransfer) => void
  readonly writeArtifact?: (outputPath: string, bytes: Uint8Array, signal: AbortSignal) => Promise<void>
}

export interface KnowledgeBundleExportResult {
  readonly transferId: string
  readonly sourceCount: number
  readonly fileSize: number
  readonly outputPath: string
}

export interface KnowledgeBundleImportResult {
  readonly transferId: string
  readonly importedSources: KnowledgeBundleImportedSource[]
}

function errorMessage(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

async function atomicWrite(outputPath: string, bytes: Uint8Array, signal: AbortSignal): Promise<void> {
  const temporaryPath = join(dirname(outputPath), `.${basename(outputPath)}.${process.pid}.${randomUUID()}.tmp`)
  try {
    signal.throwIfAborted()
    await writeFile(temporaryPath, bytes, { flag: 'wx' })
    signal.throwIfAborted()
    await rename(temporaryPath, outputPath)
  } catch (error) {
    await rm(temporaryPath, { force: true }).catch(() => undefined)
    if (signal.aborted) throw signal.reason
    throw new KnowledgeBundleError(`无法保存知识数据包：${errorMessage(error)}`)
  }
}

function delay(milliseconds: number, signal: AbortSignal): Promise<void> {
  signal.throwIfAborted()
  if (milliseconds === 0) return Promise.resolve()
  return new Promise((resolve, reject) => {
    const timer = setTimeout(() => {
      signal.removeEventListener('abort', onAbort)
      resolve()
    }, milliseconds)
    const onAbort = () => {
      clearTimeout(timer)
      reject(signal.reason)
    }
    signal.addEventListener('abort', onAbort, { once: true })
  })
}

function isSuccessful(status: string): boolean {
  return status === 'ready' || status === 'completed' || status === 'succeeded'
}

function isFailure(status: string): boolean {
  return status === 'failed' || status === 'cancelled' || status === 'canceled' || status === 'expired'
}

function awaitsDecision(status: string): boolean {
  return status === 'decision_required' || status === 'awaiting_decision' || status === 'waiting_for_decision' || status === 'requires_decision'
}

function isPending(status: string): boolean {
  return ['uploaded', 'validating', 'queued', 'running', 'importing', 'indexing', 'switching', 'exporting', 'packaging', 'pending', 'processing'].includes(status)
}

async function waitForTransfer(
  gateway: SagGateway,
  transferId: string,
  operation: 'export' | 'import',
  action: KnowledgeBundleImportAction | undefined,
  signal: AbortSignal,
  options: KnowledgeBundleWorkflowOptions,
): Promise<KnowledgeBundleTransfer> {
  let transfer = await gateway.getBundleTransfer(transferId, signal)
  let decided = false
  for (;;) {
    signal.throwIfAborted()
    options.onProgress?.(transfer)
    const status = transfer.status.toLowerCase()
    if (isSuccessful(status)) return transfer
    if (isFailure(status)) {
      throw new KnowledgeBundleError(`知识数据包${operation === 'export' ? '导出' : '导入'}失败：${transfer.error ?? transfer.status}`)
    }
    if (awaitsDecision(status)) {
      if (action === undefined || decided) throw new KnowledgeBundleError('知识数据包传输停留在冲突决策状态，请重试或在应用中检查任务。')
      const backendAction = action === 'overwrite' ? 'update' : 'new'
      if (transfer.allowedActions !== undefined && !transfer.allowedActions.includes(backendAction)) {
        throw new KnowledgeBundleError(`当前数据包不允许 ${action} 冲突处理策略。`)
      }
      if (transfer.decisionToken === undefined) throw new KnowledgeBundleError('导入决策响应缺少 decision_token，请重新上传数据包。')
      transfer = await gateway.decideBundleImport(transferId, action, transfer.decisionToken, signal)
      decided = true
      continue
    }
    if (!isPending(status)) throw new KnowledgeBundleError(`知识数据包传输返回未知状态：${transfer.status}`)
    await delay(options.pollIntervalMs ?? 1_000, signal)
    transfer = await gateway.getBundleTransfer(transferId, signal)
  }
}

function normalizeExportRequest(request: KnowledgeBundleExportRequest): KnowledgeBundleExportRequest {
  const allSources = request.allSources ?? false
  const sourceIds = request.sourceIds?.map(id => id.trim())
  if (sourceIds?.some(id => !id)) throw new KnowledgeBundleError('source_ids 不能包含空白信源 ID。')
  const selected = sourceIds === undefined ? [] : [...new Set(sourceIds)]
  if (allSources && selected.length > 0) throw new KnowledgeBundleError('all_sources 与 source_ids 不能同时使用。')
  if (!allSources && selected.length === 0) throw new KnowledgeBundleError('请指定 source_ids，或设置 all_sources=true 导出全部信源。')
  return {
    ...(allSources ? {} : { sourceIds: selected }),
    allSources,
    includeOriginals: request.includeOriginals ?? true,
    includeVectors: request.includeVectors ?? true,
  }
}

function assertZip(bytes: Uint8Array): void {
  const valid = bytes.length >= 4 && bytes[0] === 80 && bytes[1] === 75
    && ((bytes[2] === 3 && bytes[3] === 4) || (bytes[2] === 5 && bytes[3] === 6) || (bytes[2] === 7 && bytes[3] === 8))
  if (!valid) throw new KnowledgeBundleError('文件不是有效的 Zip 知识数据包。')
}

export function defaultKnowledgeBundleFilename(date = new Date()): string {
  return `knowledge-bundle-${date.toISOString().replace(/[:.]/g, '-')}.zip`
}

export async function exportKnowledgeBundle(
  gateway: SagGateway,
  request: KnowledgeBundleExportRequest,
  outputPath: string,
  signal: AbortSignal,
  options: KnowledgeBundleWorkflowOptions = {},
): Promise<KnowledgeBundleExportResult> {
  const normalized = normalizeExportRequest(request)
  if (!outputPath.trim()) throw new KnowledgeBundleError('output_path 不能为空。')
  const accepted = await gateway.exportKnowledgeBundle(normalized, signal)
  const transfer = await waitForTransfer(gateway, accepted.transferId, 'export', undefined, signal, options)
  const artifact = await gateway.downloadBundleArtifact(accepted.transferId, signal)
  const bytes = new Uint8Array(artifact)
  assertZip(bytes)
  await (options.writeArtifact ?? atomicWrite)(outputPath, bytes, signal)
  const sourceCount = transfer.sourceCount ?? normalized.sourceIds?.length
    ?? (await gateway.listSources(signal)).length
  return { transferId: accepted.transferId, sourceCount, fileSize: bytes.byteLength, outputPath }
}

export async function importKnowledgeBundle(
  gateway: SagGateway,
  bytes: Uint8Array,
  filename: string,
  action: KnowledgeBundleImportAction,
  signal: AbortSignal,
  options: KnowledgeBundleWorkflowOptions = {},
): Promise<KnowledgeBundleImportResult> {
  assertZip(bytes)
  if (!filename.trim()) throw new KnowledgeBundleError('数据包文件名不能为空。')
  const accepted = await gateway.uploadBundlePackage(bytes, filename, signal)
  const transfer = await waitForTransfer(gateway, accepted.transferId, 'import', action, signal, options)
  if (transfer.importedSources === undefined) {
    throw new KnowledgeBundleError('导入已完成，但响应缺少成功导入的信源列表。')
  }
  return { transferId: accepted.transferId, importedSources: [...transfer.importedSources] }
}
