import type { AttachmentStore } from '@deepseek-ai/dsh-attachment'
import type { GenerateOptions } from '@deepseek-ai/dsh-llm'
import { imageAssetTarget } from './api-client.js'
import type { KgGateway } from './gateway.js'
import { markdownImages } from './preview.js'

const MAX_IMAGES = 4
type Store = Pick<AttachmentStore, 'imageLimits' | 'saveImage' | 'imageHostPath'>
type Figure = { urls: string[]; caption: string }
type CitedFigure = Figure & { link: string }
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

// Rank only when the answer would overflow. Match adjacent Chinese characters,
// words and figure numbers against the question, without another model or KG call.
function selectFigures(figures: CitedFigure[], question: string, limit: number) {
  let ordered = figures
  if (question && new Set(figures.flatMap(figure => figure.urls)).size > limit) {
    const ranked = figures.map(figure => {
      const matches = new Set<string>()
      for (const [word, pair] of figure.caption.toLowerCase().matchAll(/(?=(\p{Script=Han}{2}))|[a-z]{3,}|\d+(?:[.-]\d+)+/gu)) {
        const term = pair ?? word
        if (question.includes(term)) matches.add(term)
      }
      return { figure, score: matches.size }
    }).filter(item => item.score > 0)
    if (ranked.length) ordered = ranked.sort((a, b) => b.score - a.score).map(item => item.figure)
  }
  const seen = new Set<string>()
  const selected: CitedFigure[] = []
  for (const figure of ordered) {
    const urls = figure.urls.filter(url => !seen.has(url))
    if (!urls.length || urls.length > limit) continue
    // Don't displace the next complete figure with a lower-ranked, smaller one.
    if (seen.size + urls.length > limit) break
    for (const url of urls) seen.add(url)
    selected.push({ ...figure, urls })
    if (seen.size === limit) break
  }
  return selected
}

/** Keep only the returned image addresses, scoped to one tool result. The
 * connection manager owns the transport. Never reconnect to illustrate an answer. */
export class AnswerFigures {
  private readonly hits = new Map<string, Figure[]>()

  constructor(private readonly store: Store, private readonly current: (sessionId: string) => ActiveReader | undefined) {}

  remember(apiUrl: string, owner: string, callId: string, href: string, hit: FigureHit): void {
    const key = JSON.stringify([owner, callId, href])
    const figures = this.hits.get(key) ?? []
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
      if (urls.size && urls.size <= MAX_IMAGES) figures.push({ urls: [...urls], caption: label(candidate.caption) })
    }
    if (!figures.length) return
    this.hits.set(key, figures)
    if (this.hits.size > 256) this.hits.delete(this.hits.keys().next().value!)
  }

  async render(
    options: GenerateOptions, targets: ReadonlyMap<string, string | null>, calls: ReadonlyMap<string, string[]>, question: string,
  ): Promise<string> {
    if (!options.sessionId || !this.hits.size || options.signal?.aborted) return ''
    const reader = this.current(options.sessionId)
    if (!reader) return ''
    const { maxImageBytes, maxImagesPerMessage, maxMessageImageBytes } = this.store.imageLimits
    const cited: CitedFigure[] = []
    for (const [number, href] of targets) {
      if (!href) continue
      for (const callId of calls.get(href) ?? []) {
        for (const figure of this.hits.get(JSON.stringify([reader.owner, callId, href])) ?? []) {
          cited.push({ ...figure, link: '[[' + number + '] ' + figure.caption + '](' + href + ')' })
        }
      }
    }
    const selected = selectFigures(cited, question.toLowerCase(), Math.min(MAX_IMAGES, maxImagesPerMessage))
    if (!selected.length) return ''
    const deadline = AbortSignal.timeout(5000)
    const signal = options.signal ? AbortSignal.any([options.signal, deadline]) : deadline
    const maxBytes = Math.min(maxImageBytes, maxMessageImageBytes, 6 * 1024 * 1024)
    const load = async (imageUrl: string) => {
      try {
        const data = await reader.gateway.readImage({ imageUrl, maxBytes }, signal)
        signal.throwIfAborted()
        const image = await this.store.saveImage({ data: data.data, name: data.name, mediaType: data.mediaType })
        const path = this.store.imageHostPath(image)?.replaceAll('\\', '/')
        if (path && !/[<>\r\n]/u.test(path)) return { path, bytes: image.bytes }
      } catch {
        // A missing, oversized or unavailable asset must not break the answer.
      }
    }
    const files = await Promise.all(selected.map(figure => Promise.all(figure.urls.map(load))))
    const shown = new Set<string>()
    const parts: string[] = []
    let remaining = maxMessageImageBytes
    for (const [i, panels] of files.entries()) {
      const figure = selected[i]!
      const start = parts.length
      for (const file of panels) {
        if (!file || file.bytes > remaining || shown.has(file.path)) continue
        shown.add(file.path)
        remaining -= file.bytes
        parts.push('![' + figure.caption + '](<' + file.path + '>)')
      }
      if (parts.length > start) parts.push(figure.link)
    }
    return parts.join('\n\n')
  }
}
