import type { AttachmentStore } from '@deepseek-ai/dsh-attachment'
import type { GenerateOptions } from '@deepseek-ai/dsh-llm'
import { randomBytes } from 'node:crypto'
import { imageAssetTarget } from './api-client.js'
import type { KgGateway } from './gateway.js'
import { markdownImages } from './preview.js'

type Store = Pick<AttachmentStore, 'imageLimits' | 'saveImage' | 'imageHostPath'>
type Figure = { urls: string[]; caption: string }
type StoredFigure = Figure & { ref: string }
type SelectedFigure = Figure & { link: string }
type ActiveReader = { owner: string; gateway: Pick<KgGateway, 'readImage'> }

export interface FigureHit {
  sourceId: string
  content?: string
  imageUrl?: string
  caption?: string
}

function candidates(hit: FigureHit): Figure[] {
  if (hit.imageUrl) return [{ urls: [hit.imageUrl], caption: hit.caption ?? '' }]
  const text = hit.content ?? ''
  const images = markdownImages(text)
  const figures: Figure[] = []
  let panels: string[] = []
  for (const [i, { url, end, caption }] of images.entries()) {
    if (!url) continue
    panels.push(url)
    const next = images[i + 1]
    const after = text.slice(end, Math.min(next?.start ?? text.length, end + 192)).trim()
    // An uninterrupted run of unlabeled panels can share a title below the last one.
    if (next?.url && next.start - end < 192 && /^(?:图片|image)$/iu.test(caption)
      && /^(?:[（(][a-z\d][)）])?$/iu.test(after)) continue
    const line = after.split(/\r?\n/u, 1)[0]!
    if (/^(?:图|Fig(?:ure)?\.?)\s*\d/iu.test(line)) {
      figures.push({ urls: panels, caption: line })
    } else {
      for (const panel of panels) figures.push({ urls: [panel], caption: panel === url ? caption : '' })
    }
    panels = []
  }
  return figures
}

function label(caption: string) {
  const plain = caption.replace(/[\p{Cc}\p{Cf}]/gu, ' ').trim().slice(0, 120)
  if (!plain || /^(?:图片|image)$/iu.test(plain)) return '原文插图'
  return plain.replace(/([\\[\]!*<>_~$`|&])/gu, '\\$1')
}

/** Only tool results can register image addresses. The model chooses which of
 * their Markdown images to use and where they belong in the answer. */
export class AnswerFigures {
  private readonly hits = new Map<string, StoredFigure[]>()

  constructor(private readonly store: Store, private readonly current: (sessionId: string) => ActiveReader | undefined) {}

  remember(apiUrl: string, owner: string, callId: string, href: string, hit: FigureHit): string[] {
    const key = JSON.stringify([owner, callId, href])
    const figures = this.hits.get(key) ?? []
    const markdown: string[] = []
    for (const candidate of candidates(hit)) {
      if (figures.length >= 48) break
      const urls = new Set<string>()
      for (const url of candidate.urls) {
        if (url.length > 4096) continue
        try {
          const target = imageAssetTarget(apiUrl, url)
          const publications = target.url.searchParams.getAll('publication')
          if (target.sourceId === hit.sourceId && publications.length === 1 && publications[0]) urls.add(target.url.href)
        } catch {
          // Raw Markdown can contain unrelated or malformed external images.
        }
      }
      if (!urls.size || urls.size > this.store.imageLimits.maxImagesPerMessage) continue
      const ref = 'aim-figure:' + randomBytes(9).toString('base64url')
      const caption = label(candidate.caption)
      figures.push({ urls: [...urls], caption, ref })
      markdown.push('![' + caption + '](' + ref + ')')
    }
    if (figures.length) {
      this.hits.set(key, figures)
      if (this.hits.size > 256) this.hits.delete(this.hits.keys().next().value!)
    }
    return markdown
  }

  private index(owner: string, targets: ReadonlyMap<string, string | null>, calls: ReadonlyMap<string, string[]>) {
    const available = new Map<string, SelectedFigure>()
    const numbers = new Map([...targets].map(([number, href]) => [href, number]))
    for (const [href, ids] of calls) {
      const number = numbers.get(href)
      for (const callId of ids) {
        for (const figure of this.hits.get(JSON.stringify([owner, callId, href])) ?? []) {
          const title = (number ? '[' + number + '] ' : '') + figure.caption
          const selected = { ...figure, link: '[' + title + '](' + href + ')' }
          available.set(figure.ref, selected)
          // The short reference selects the full figure. A copied source URL
          // selects just that panel, even when several panels share a title.
          for (const url of figure.urls) {
            if (available.has(url) && !number) continue
            const asset = new URL(url)
            const panel = { ...selected, urls: [url] }
            available.set(url, panel)
            available.set(asset.pathname + asset.search, panel)
          }
        }
      }
    }
    return available
  }

  async render(
    text: string, options: GenerateOptions, targets: ReadonlyMap<string, string | null>, calls: ReadonlyMap<string, string[]>,
  ): Promise<string> {
    const reader = options.sessionId && !options.signal?.aborted ? this.current(options.sessionId) : undefined
    const { maxImageBytes, maxImagesPerMessage, maxMessageImageBytes } = this.store.imageLimits
    const available = reader && this.index(reader.owner, targets, calls)
    const seen = new Set<string>()
    const edits: { start: number; end: number; figure?: SelectedFigure }[] = []
    for (const { start, end, url } of markdownImages(text)) {
      if (!url) continue
      const figure = available?.get(url)
      if (!figure) {
        if (url.startsWith('aim-figure:')) edits.push({ start, end })
        continue
      }
      const urls = figure.urls.filter(asset => !seen.has(asset))
      if (!urls.length || seen.size + urls.length > maxImagesPerMessage) {
        edits.push({ start, end })
        continue
      }
      for (const asset of urls) seen.add(asset)
      edits.push({ start, end, figure: { ...figure, urls } })
    }
    if (!edits.length) return text
    const deadline = AbortSignal.timeout(5000)
    const signal = options.signal ? AbortSignal.any([options.signal, deadline]) : deadline
    const maxBytes = Math.min(maxImageBytes, maxMessageImageBytes, 6 * 1024 * 1024)
    const load = async (imageUrl: string) => {
      try {
        if (!reader) return
        const data = await reader.gateway.readImage({ imageUrl, maxBytes }, signal)
        signal.throwIfAborted()
        const image = await this.store.saveImage({ data: data.data, name: data.name, mediaType: data.mediaType })
        const path = this.store.imageHostPath(image)?.replaceAll('\\', '/')
        if (path && !/[<>\r\n]/u.test(path)) return { path, bytes: image.bytes }
      } catch {
        // A missing, oversized or unavailable asset must not break the answer.
      }
    }
    const files = await Promise.all(edits.map(({ figure }) => Promise.all(figure?.urls.map(load) ?? [])))
    const shown = new Set<string>()
    let remaining = maxMessageImageBytes
    let result = ''
    let cursor = 0
    for (const [i, { start, end, figure }] of edits.entries()) {
      result += text.slice(cursor, start)
      cursor = end
      if (!figure) continue
      const parts: string[] = []
      for (const file of files[i]!) {
        if (!file || file.bytes > remaining || shown.has(file.path)) continue
        shown.add(file.path)
        remaining -= file.bytes
        parts.push('![' + figure.caption + '](<' + file.path + '>)')
      }
      // If a file is unavailable the source still opens at the cited passage.
      result += [...parts, figure.link].join('\n\n')
    }
    return result + text.slice(cursor)
  }
}
