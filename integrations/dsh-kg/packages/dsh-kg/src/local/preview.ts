import { withFileLock, writeFileAtomic } from '@deepseek-ai/dsh-atomic-write'
import { fromMarkdown } from 'mdast-util-from-markdown'
import { createHash } from 'node:crypto'
import { lstat, mkdir, readFile, readdir, rm, utimes } from 'node:fs/promises'
import { basename, dirname, join } from 'node:path'
import type { LocalConnection } from '../tools/local.js'
import { imageAssetTarget, KgApiError, readBounded } from './api-client.js'
import type { CitationTarget } from './citations.js'

type View = 'markdown' | 'pdf' | 'original' | 'source'
const MiB = 1024 * 1024

export class PreviewFailure extends Error {
  constructor(readonly status: number, message: string) { super(message) }
}

// Two different citations can reach the same file concurrently. Windows
// also refuses to rename a temporary file over a read-only destination.
async function cacheFile(path: string, data: Buffer): Promise<void> {
  await mkdir(dirname(path), { recursive: true, mode: 0o700 })
  await withFileLock(path, async () => {
    const info = await lstat(path).catch(() => undefined)
    if (info) {
      if (!info.isFile() || info.nlink !== 1) throw new PreviewFailure(409, '本地预览路径不可用。')
      if (!(info.mode & 0o222) && info.size === data.length && (await readFile(path)).equals(data)) return
      // A previously unavailable illustration may now be available. Always
      // regenerate from the freshly checked publication, never from local edits.
      if (process.platform === 'win32') await rm(path)
    }
    await writeFileAtomic(path, data, { mode: 0o400, dirMode: 0o700 })
  })
}

/** Only generated preview directories are disposable. Keep the citation index. */
export async function prunePreviews(cache: string, active: string): Promise<void> {
  const cutoff = Date.now() - 24 * 3600_000
  const recent = []
  for (const entry of await readdir(cache, { withFileTypes: true })) {
    if (!entry.isDirectory() || !/^[\w-]{22}$/u.test(entry.name)) continue
    const path = join(cache, entry.name)
    const info = await lstat(path).catch(() => undefined)
    if (info?.isDirectory()) recent.push({ path, used: entry.name === active ? Infinity : info.mtimeMs })
  }
  recent.sort((a, b) => b.used - a.used)
  let size = 0
  for (const { path, used } of recent) {
    if (used >= cutoff && size <= 512 * MiB) {
      const files = await readdir(path, { recursive: true, withFileTypes: true })
      for (const file of files) {
        if (file.isFile()) size += (await lstat(join(file.parentPath, file.name))).size
      }
    }
    if (Number.isFinite(used) && (used < cutoff || size > 512 * MiB)) {
      await rm(path, { recursive: true, force: true })
    }
  }
}

function safeName(name: string): string {
  const stem = basename(name.replaceAll('\\', '/')).replace(/\.[^.]*$/u, '')
    .replace(/[<>:"|?*#%/\\\p{Cc}\p{Cf}]/gu, '_').trim().slice(0, 72)
  return !stem || /^(?:con|prn|aux|nul|com\d|lpt\d)(?:\.|$)/iu.test(stem) ? 'KG' : stem
}

/** Resolve inline and reference-style Markdown images, excluding code examples. */
export function markdownImages(text: string) {
  if (!/!\[|<img\b/iu.test(text)) return []
  const tree = fromMarkdown(text)
  const targets = new Map<string, string>()
  const replacements: { start: number; end: number; url?: string; caption: string }[] = []
  for (const node of tree.children) {
    if (node.type === 'definition' && !targets.has(node.identifier)) targets.set(node.identifier, node.url)
  }
  const walk = (node: typeof tree | typeof tree.children[number]): void => {
    if ('children' in node) for (const child of node.children) walk(child)
    const start = node.position?.start.offset
    const end = node.position?.end.offset
    if (start === undefined || end === undefined) return
    if (node.type === 'image' || node.type === 'imageReference') {
      const url = node.type === 'image' ? node.url : targets.get(node.identifier)
      const caption = (node.alt || '图片').replace(/[\r\n]+/gu, ' ')
      replacements.push({ start, end, caption, ...(url ? { url } : {}) })
    } else if (node.type === 'html' && /<img\b/iu.test(node.value)) {
      replacements.push({ start, end, caption: '图片' })
    }
  }
  walk(tree)
  return replacements
}

/** Only fetch assets owned by this publication. Preserve line breaks and code examples. */
async function previewMarkdown(
  text: string, connection: LocalConnection, sourceId: string, publication: unknown, directory: string, signal: AbortSignal,
  images: Map<string, string>,
): Promise<string> {
  const replacements = markdownImages(text)
  if (!replacements.length) return text
  const assets = new Map<string, string>()
  let remaining = 24 * MiB
  async function localImage(raw: string): Promise<string> {
    if (!publication) return ''
    const asset = imageAssetTarget(connection.descriptor.apiUrl, raw)
    if (asset.sourceId !== sourceId || asset.url.searchParams.getAll('publication').length !== 1
      || asset.url.searchParams.get('publication') !== publication) return ''
    const saved = assets.get(asset.url.href)
    if (saved !== undefined) return saved
    if (remaining <= 0 || assets.size >= 48) return ''
    assets.set(asset.url.href, '')
    // The enclosing document has just been authorized. Reuse its immutable
    // assets across passages only if their content-addressed files still match.
    const key = JSON.stringify([directory, asset.url.href])
    const cached = images.get(key)
    if (cached) {
      const path = join(directory, cached)
      const info = await lstat(path).catch(() => undefined)
      if (info?.isFile() && !(info.mode & 0o222) && info.size <= Math.min(remaining, 6 * MiB)
        && createHash('sha256').update(await readFile(path)).digest('hex') === basename(cached).split('.')[0]) {
        remaining -= info.size
        assets.set(asset.url.href, cached)
        return cached
      }
      images.delete(key)
    }
    const { data, mediaType } = await connection.gateway.readImage({
      imageUrl: asset.url.href, maxBytes: Math.min(remaining, 6 * MiB),
    }, signal)
    remaining -= data.length
    const ext = { 'image/jpeg': 'jpg', 'image/png': 'png', 'image/webp': 'webp', 'image/gif': 'gif' }[mediaType]
    const file = `./images/${createHash('sha256').update(data).digest('hex')}.${ext}`
    await cacheFile(join(directory, file), Buffer.from(data))
    if (images.size >= 256) images.delete(images.keys().next().value!)
    images.set(key, file)
    assets.set(asset.url.href, file)
    return file
  }
  let cursor = 0
  const parts: string[] = []
  for (const { start, end, url, caption: alt } of replacements) {
    const caption = alt.replace(/([\\[\]!*<>])/gu, '\\$1')
    const path = url ? await localImage(url).catch(() => '') : ''
    signal.throwIfAborted()
    const breaks = text.slice(start, end).match(/\n/gu)?.length ?? 0
    parts.push(text.slice(cursor, start), path ? `![${caption}](${path})` : caption, '\n'.repeat(breaks))
    cursor = end
  }
  return parts.join('') + text.slice(cursor)
}

function previewLocation(value: unknown) {
  const raw = value as Record<string, unknown> | null
  const start = raw?.start_line
  const end = raw?.end_line
  const startLine = typeof start === 'number' && Number.isSafeInteger(start) && start > 0 ? start : null
  const endLine = startLine && typeof end === 'number' && Number.isSafeInteger(end) && end >= startLine ? end : startLine
  const match = startLine && (raw?.match === 'exact' || raw?.match === 'heading') ? raw.match : 'none'
  return { match, startLine, endLine, heading: typeof raw?.heading === 'string' ? raw.heading : '' }
}

export async function materializePreview(
  connection: LocalConnection, target: CitationTarget, view: View, directory: string, signal: AbortSignal,
  images: Map<string, string>,
) {
  const { sourceId, chunkId, documentId, revision, filename, pcdRow } = target
  const { apiUrl, accessToken } = connection.descriptor
  const route = chunkId
    ? `chunks/${encodeURIComponent(chunkId)}/preview`
    : `documents/${encodeURIComponent(documentId)}/citation-preview`
  const url = pcdRow
    ? new URL(`${apiUrl}/manufacturing/pcd/${encodeURIComponent(sourceId)}/${encodeURIComponent(revision)}/rows/${pcdRow}/preview`)
    : new URL(`${apiUrl}/sources/${encodeURIComponent(sourceId)}/${route}`)
  if (!pcdRow) {
    url.searchParams.set('revision', revision)
    url.searchParams.set('view', view === 'source' ? 'markdown' : view)
  }
  // Even a warm preview must pass the current visibility and revision checks.
  const response = await fetch(url, { headers: { Authorization: `Bearer ${accessToken}` }, redirect: 'error', signal })
  if (!response.ok) {
    await response.body?.cancel()
    if (response.status === 401 || response.status === 403) throw new PreviewFailure(403, '暂无权限查看此原文。')
    if (response.status === 404 || response.status === 409) throw new PreviewFailure(404, '原文已删除、版本已变更或原始文件不可用。')
    throw new PreviewFailure(502, '知识库未能返回原文，请稍后重试。')
  }
  const contentType = response.headers.get('content-type')?.split(';')[0]
  const bytes = await readBounded(response, 32 * MiB).catch(error => {
    if (error instanceof KgApiError && error.status === 413) throw new PreviewFailure(413, '文件超过 32 MiB 预览上限。')
    throw error
  })
  if (pcdRow) {
    if (contentType !== 'image/png' || !bytes.subarray(0, 8).equals(Buffer.from('89504e470d0a1a0a', 'hex'))) {
      throw new PreviewFailure(415, '工况原页格式无效。')
    }
    const path = join(directory, `${safeName(filename)}-p1-row${pcdRow}.png`)
    await cacheFile(path, bytes)
    await utimes(directory, new Date(), new Date())
    return { path, documentId, revision, filename }
  }
  const suffix = { markdown: '.aim.md', source: '.md.txt', original: '.original.md.txt', pdf: '.pdf' }[view]
  const path = join(directory, safeName(filename) + suffix)
  const metadata = { path, documentId, revision, filename }
  if (view === 'pdf') {
    if (contentType !== 'application/pdf' || !bytes.subarray(0, 1024).includes('%PDF-')) throw new PreviewFailure(415, 'PDF 原件格式无效。')
    await cacheFile(path, bytes)
    await utimes(directory, new Date(), new Date())
    return metadata
  }
  if (contentType !== 'application/json') throw new PreviewFailure(415, '无法识别原文格式。')
  const data = JSON.parse(bytes.toString('utf8')) as Record<string, unknown>
  if (data.document_id !== documentId || data.revision !== revision || typeof data.markdown !== 'string') {
    throw new PreviewFailure(409, '原文版本已变更，请重新检索。')
  }
  // Original uploads and raw source must not render untrusted image URLs.
  const markdown = view === 'markdown'
    ? await previewMarkdown(data.markdown, connection, sourceId, data.image_publication, directory, signal, images)
    : data.markdown
  await cacheFile(path, Buffer.from(markdown))
  await utimes(directory, new Date(), new Date())
  const labels = data.formula_labels
  return {
    ...metadata, location: previewLocation(data.location), hasPdf: data.has_pdf === true, hasOriginalMarkdown: data.has_original_markdown === true,
    ...(chunkId && view === 'markdown' && Array.isArray(labels) && labels.length && labels.every(label => typeof label === 'string')
      ? { formulaLabels: labels as string[] } : {}),
  }
}
