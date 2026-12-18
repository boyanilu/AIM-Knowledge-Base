import type { GenerateOptions, StreamChunk } from '@deepseek-ai/dsh-llm'
import { fromMarkdown } from 'mdast-util-from-markdown'
import type { AnswerFigures } from './answer-figures.js'

// Plain source rows may be bullets or separate lines in one paragraph.
// Never pull another marker, a table cell or adjacent markup into the link.
function sourceEnd(text: string, start: number, end: number, nodeEnd: number): number {
  const prefix = text.slice(text.lastIndexOf('\n', start - 1) + 1, start)
  if (!/^[ \t]*(?:(?:[-+*]|\d+[.)])[ \t]+)?$/u.test(prefix)) return end
  const newline = text.indexOf('\n', end)
  const title = text.slice(end, newline < 0 ? undefined : newline).trimEnd()
  return end + title.length <= nodeEnd && !/[[\]|]/u.test(title) ? end + title.length : end
}

// A number belongs to one answer, not to a search result's rank. Only reuse
// links that the model actually paired with that number in this answer.
function completeLinks(text: string, available: ReadonlySet<string>) {
  const tree = fromMarkdown(text)
  const targets = new Map<string, string | null>()
  const markers: { number: string; start: number; end: number }[] = []
  type Node = typeof tree | typeof tree.children[number]

  function visit(node: Node): void {
    if (node.type === 'link') {
      const first = node.children[0]
      const label = first?.type === 'text' ? first.value.trim() : ''
      const number = /^\[([1-9]\d*)\](?!\[)/u.exec(label)?.[1] ?? /^([1-9]\d*)$/u.exec(label)?.[1]
      if (number) {
        const previous = targets.get(number)
        targets.set(number, previous === undefined || previous === node.url ? node.url : null)
      }
      return
    }
    if (node.type === 'linkReference' || node.type === 'blockquote') return
    if ('children' in node) {
      for (const child of node.children) visit(child)
      return
    }
    if (node.type !== 'text') return
    const start = node.position?.start.offset
    const end = node.position?.end.offset
    if (start === undefined || end === undefined) return
    // Work against source offsets. Decoded Markdown loses backslashes and
    // entities. Leave examples, math, images and existing links untouched.
    const raw = text.slice(start, end)
    const tokens = /\\\([\s\S]*?\\\)|\\\[[\s\S]*?\\\]|\$\$[\s\S]*?\$\$|\$[^$\n]+\$|(?<![!\\[])\[([1-9]\d*)\](?!\])/gu
    for (const match of raw.matchAll(tokens)) {
      if (!match[1]) continue
      const offset = start + match.index
      const after = offset + match[0].length
      const lineStart = match.index === 0 || raw[match.index - 1] === '\n'
      markers.push({ number: match[1], start: offset, end: lineStart ? sourceEnd(text, offset, after, end) : after })
    }
  }
  visit(tree)
  let result = ''
  let cursor = 0
  for (const marker of markers) {
    const href = targets.get(marker.number)
    if (!href || !available.has(href)) continue
    result += text.slice(cursor, marker.start) + '[' + text.slice(marker.start, marker.end) + '](' + href + ')'
    cursor = marker.end
  }
  return { text: result + text.slice(cursor), targets }
}

function toolLinks(messages: GenerateOptions['messages']) {
  const calls = new Set<string>()
  const links = new Set<string>()
  const current = new Map<string, string[]>()
  for (const message of messages) {
    if (message.role === 'user' && (!message.source || message.source.kind === 'user')) {
      current.clear()
      calls.clear()
    } else if (message.role === 'assistant') {
      for (const block of message.content) {
        if (block.type === 'tool-call' && (block.name === 'kg_search' || block.name === 'kg_read')) calls.add(block.id)
      }
    } else if (message.role === 'tool' && calls.delete(message.toolCallId) && !message.isError) {
      for (const block of message.content) {
        if (block.type !== 'text') continue
        for (const match of block.text.matchAll(/^[ \t]*citation_href: (\.\/\.aim-citations\/c_[\w-]{22}\.aimref)[ \t]*$/gmu)) {
          const href = match[1]!
          links.add(href)
          const ids = current.get(href) ?? []
          if (!ids.includes(message.toolCallId)) ids.push(message.toolCallId)
          current.set(href, ids)
        }
      }
    }
  }
  return { links, current }
}

// DSH streams deltas live, then commits the assembled block from block-end.
// The reference list can supply a link for a marker many deltas earlier.
export async function* linkCitations(
  options: GenerateOptions, next: () => AsyncIterable<StreamChunk>, figures?: AnswerFigures,
): AsyncIterable<StreamChunk> {
  let available: ReturnType<typeof toolLinks> | undefined
  for await (const chunk of next()) {
    if (!options.sessionId || options.purpose || chunk.type !== 'block-end'
      || chunk.block.type !== 'text' || !/(?:\.aim-citations\/|aim-figure:|\/assets\/)/u.test(chunk.block.text)) {
      yield chunk
      continue
    }
    let text = chunk.block.text
    try {
      available ??= toolLinks(options.messages)
      const answer = completeLinks(text, available.links)
      text = answer.text
      if (figures && text.includes('![') && (text.includes('aim-figure:') || text.includes('/assets/'))) {
        text = await figures.render(text, options, answer.targets, available.current)
      }
    } catch {
      // A Markdown parsing failure must never interrupt a completed answer.
    }
    yield text === chunk.block.text ? chunk : { ...chunk, block: { ...chunk.block, text } }
  }
}
