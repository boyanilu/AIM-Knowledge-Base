import type { AttachmentStore } from '@deepseek-ai/dsh-attachment'
import type { GenerateOptions } from '@deepseek-ai/dsh-llm'
import { imageAssetTarget } from './api-client.js'
import type { KgGateway } from './gateway.js'
import { markdownImages } from './preview.js'

const MAX_FIGURES = 4
type Store = Pick<AttachmentStore, 'imageLimits' | 'saveImage' | 'imageHostPath'>
type Asset = { imageUrl: string; caption: string }
type ActiveReader = { owner: string; gateway: Pick<KgGateway, 'readImage'> }

export interface FigureHit {
  sourceId: string
  content?: string
  imageUrl?: string
  caption?: string
}

function candidates(hit: FigureHit) {
  if (hit.imageUrl) return [{ url: hit.imageUrl, caption: hit.caption }]
  const text = hit.content ?? ''
  return markdownImages(text).map(({ url, end, caption }) => {
    // Parsed books often have empty alt text, with (a), (b) or a shared
    // figure title on the following line. Never copy an arbitrary paragraph.
    const next = text.slice(end, end + 192).trimStart().split(/\r?\n/u, 1)[0]?.trim()
    const label = next && /^(?:(?:图|Fig(?:ure)?\.?)\s*\d|[（(][a-z\d][)）]$)/iu.test(next) ? next : caption
    return { url, caption: label }
  })
}

function label(caption: string | undefined) {
  const plain = caption?.replace(/[\p{Cc}\p{Cf}]/gu, ' ').trim().slice(0, 120)
  if (!plain || /^(?:图片|image)$/iu.test(plain)) return '原文插图'
  return plain.replace(/([\\[\]!*<>_~$`|&])/gu, '\\$1')
}

/** Keep only the returned image addresses, scoped to one tool result. The
 * connection manager owns the transport. Never reconnect to illustrate an answer. */
export class AnswerFigures {
  private readonly hits = new Map<string, Asset[]>()

  constructor(private readonly store: Store, private readonly current: (sessionId: string) => ActiveReader | undefined) {}

  remember(apiUrl: string, owner: string, callId: string, href: string, hit: FigureHit): void {
    const key = JSON.stringify([owner, callId, href])
    const assets = this.hits.get(key) ?? []
    for (const { url, caption } of candidates(hit)) {
      if (!url || url.length > 4096 || assets.length >= MAX_FIGURES) continue
      try {
        const target = imageAssetTarget(apiUrl, url)
        const publications = target.url.searchParams.getAll('publication')
        if (target.sourceId !== hit.sourceId || publications.length !== 1 || !publications[0]) continue
        const imageUrl = target.url.href
        if (assets.some(item => item.imageUrl === imageUrl)) continue
        assets.push({ imageUrl, caption: label(caption) })
      } catch {
        // Raw Markdown can contain unrelated or malformed external images.
      }
    }
    if (!assets.length) return
    this.hits.set(key, assets)
    if (this.hits.size > 256) this.hits.delete(this.hits.keys().next().value!)
  }

  async render(
    options: GenerateOptions, targets: ReadonlyMap<string, string | null>, calls: ReadonlyMap<string, string[]>,
  ): Promise<string> {
    if (!options.sessionId || !this.hits.size || options.signal?.aborted) return ''
    const reader = this.current(options.sessionId)
    if (!reader) return ''
    const { maxImageBytes, maxImagesPerMessage, maxMessageImageBytes } = this.store.imageLimits
    const limit = Math.min(MAX_FIGURES, maxImagesPerMessage)
    const selected = new Map<string, Asset & { link: string }>()
    for (const [number, href] of targets) {
      if (!href) continue
      for (const callId of calls.get(href) ?? []) {
        for (const asset of this.hits.get(JSON.stringify([reader.owner, callId, href])) ?? []) {
          if (selected.size >= limit || selected.has(asset.imageUrl)) continue
          selected.set(asset.imageUrl, { ...asset, link: '[[' + number + '] ' + asset.caption + '](' + href + ')' })
        }
      }
    }
    if (!selected.size) return ''
    const deadline = AbortSignal.timeout(5000)
    const signal = options.signal ? AbortSignal.any([options.signal, deadline]) : deadline
    const maxBytes = Math.min(maxImageBytes, maxMessageImageBytes, 6 * 1024 * 1024)
    const files = await Promise.all([...selected.values()].map(async ({ imageUrl, caption, link }) => {
      try {
        const data = await reader.gateway.readImage({ imageUrl, maxBytes }, signal)
        signal.throwIfAborted()
        const image = await this.store.saveImage({ data: data.data, name: data.name, mediaType: data.mediaType })
        const path = this.store.imageHostPath(image)?.replaceAll('\\', '/')
        if (path && !/[<>\r\n]/u.test(path)) return { path, bytes: image.bytes, text: '![' + caption + '](<' + path + '>)\n\n' + link }
      } catch {
        // A missing, oversized or unavailable asset must not break the answer.
      }
    }))
    const figures = new Map<string, string>()
    let remaining = maxMessageImageBytes
    for (const file of files) {
      if (!file || file.bytes > remaining || figures.has(file.path)) continue
      remaining -= file.bytes
      figures.set(file.path, file.text)
    }
    return [...figures.values()].join('\n\n')
  }
}
