import type { GenerateOptions, StreamChunk } from '@deepseek-ai/dsh-llm'
import { fromMarkdown } from 'mdast-util-from-markdown'
import type { AnswerFigures } from './answer-figures.js'

// A space in ". /" makes Markdown treat the whole link as plain text. Match
// it before isolated markers so its label cannot be linked a second time.
const math = /\\\([\s\S]*?\\\)|\\\[[\s\S]*?\\\]|\$\$[\s\S]*?\$\$|\$[^$\n]+\$/u
const spacedLink = /(?<![!\\[])\[(?<label>(?:\[[1-9]\d*\])?[^[\]\r\n|]*)\]\(\.[ \t]+(?<path>\/\.aim-citations\/c_[\w-]{22}\.aimref)\)/u
const marker = /(?<![!\\[])\[(?<number>[1-9]\d*)\](?!\])/u
const tokens = new RegExp([math.source, spacedLink.source, marker.source].join('|'), 'gu')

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
  let hasCitation = false
  type Edit = { start: number; end: number } & ({ number: string } | { label: string; href: string })
  const edits: Edit[] = []
  type Node = typeof tree | typeof tree.children[number]

  function remember(label: string, href: string) {
    if (available.has(href)) hasCitation = true
    const number = /^\[([1-9]\d*)\](?!\[)/u.exec(label)?.[1] ?? /^([1-9]\d*)$/u.exec(label)?.[1]
    if (number) {
      const previous = targets.get(number)
      targets.set(number, previous === undefined || previous === href ? href : null)
    }
  }

  function visit(node: Node): void {
    if (node.type === 'link') {
      const first = node.children[0]
      remember(first?.type === 'text' ? first.value.trim() : '', node.url)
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
    for (const match of raw.matchAll(tokens)) {
      const { label, path, number } = match.groups!
      const offset = start + match.index
      const after = offset + match[0].length
      if (path && label !== undefined) {
        const href = '.' + path
        if (!available.has(href)) continue
        remember(label.trim(), href)
        edits.push({ start: offset, end: after, label, href })
        continue
      }
      if (!number) continue
      const lineStart = match.index === 0 || raw[match.index - 1] === '\n'
      edits.push({ number, start: offset, end: lineStart ? sourceEnd(text, offset, after, end) : after })
    }
  }
  visit(tree)
  let result = ''
  let cursor = 0
  for (const edit of edits) {
    const href = 'href' in edit ? edit.href : targets.get(edit.number)
    if (!href || !available.has(href)) continue
    const label = 'label' in edit ? edit.label : text.slice(edit.start, edit.end)
    result += text.slice(cursor, edit.start) + '[' + label + '](' + href + ')'
    cursor = edit.end
  }
  return { text: result + text.slice(cursor), targets, hasCitation }
}

// PCD results are structured JSON. Never infer a file or a row from a model's
// numbering, or treat Markdown inside untrusted cells as a citation.
function pcdLinks(text: string, rows: Map<string, string>) {
  const hits = (JSON.parse(text) as { hits?: Record<string, unknown>[] }).hits
  if (!Array.isArray(hits)) return
  for (const { citation_href, code, row_no, page } of hits) {
    if (typeof citation_href !== 'string' || !/^\.\/\.aim-citations\/c_[\w-]{22}\.aimref$/u.test(citation_href)
      || typeof code !== 'string' || !/^PCD-[A-Z0-9-]{1,124}$/u.test(code)
      || page !== 1 || typeof row_no !== 'number' || !Number.isSafeInteger(row_no) || row_no < 1 || row_no > 999) continue
    rows.set(citation_href, `${code} · 第 ${page} 页 · 工况 ${row_no}`)
  }
}

function toolLinks(messages: GenerateOptions['messages']) {
  const calls = new Set<string>()
  const pcdCalls = new Set<string>()
  const rows = new Map<string, string>()
  const links = new Set<string>()
  const current = new Map<string, string[]>()
  for (const message of messages) {
    if (message.role === 'user' && (!message.source || message.source.kind === 'user')) {
      current.clear()
      calls.clear()
      pcdCalls.clear()
      rows.clear()
    } else if (message.role === 'assistant') {
      for (const block of message.content) {
        if (block.type === 'tool-call' && (block.name === 'kg_search' || block.name === 'kg_read')) calls.add(block.id)
        if (block.type === 'tool-call' && block.name === 'kg_search_pcd') pcdCalls.add(block.id)
      }
    } else if (message.role === 'tool' && pcdCalls.delete(message.toolCallId)) {
      // An empty, failed or newer page supersedes earlier fallback examples.
      rows.clear()
      if (message.isError) continue
      for (const block of message.content) {
        if (block.type !== 'text') continue
        try { pcdLinks(block.text, rows) } catch { /* Partial or truncated output. */ }
      }
      for (const href of rows.keys()) links.add(href)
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
  return { links, current, rows }
}

// DSH streams deltas live, then commits the assembled block from block-end.
// The reference list can supply a link for a marker many deltas earlier.
export async function* linkCitations(
  options: GenerateOptions, next: () => AsyncIterable<StreamChunk>, figures?: AnswerFigures,
): AsyncIterable<StreamChunk> {
  let available: ReturnType<typeof toolLinks> | undefined
  let pending: { original: StreamChunk; fallback: StreamChunk; usage: StreamChunk[] } | undefined
  for await (const chunk of next()) {
    // A text block may announce another tool call. Only add examples when
    // the turn finishes normally. Deltas have already been streamed live.
    if (pending) {
      if (chunk.type === 'usage') {
        pending.usage.push(chunk)
        continue
      }
      yield chunk.type === 'finish' && chunk.reason.kind === 'stop' ? pending.fallback : pending.original
      yield* pending.usage
      pending = undefined
    }
    if (!options.sessionId || options.purpose || chunk.type !== 'block-end'
      || chunk.block.type !== 'text' || !chunk.block.text.trim()) {
      yield chunk
      continue
    }
    let text = chunk.block.text
    try {
      available ??= toolLinks(options.messages)
      if (!available.rows.size && !/(?:\.aim-citations\/|aim-figure:|\/assets\/)/u.test(text)) {
        yield chunk
        continue
      }
      const answer = completeLinks(text, available.links)
      text = answer.text
      if (figures && text.includes('![') && (text.includes('aim-figure:') || text.includes('/assets/'))) {
        text = await figures.render(text, options, answer.targets, available.current)
      }
      if (available.rows.size && !answer.hasCitation) {
        const examples = [...available.rows].map(([href, label]) => `- [${label}](${href})`).join('\n')
        pending = {
          original: chunk, usage: [],
          fallback: { ...chunk, block: { ...chunk.block, text: text + '\n\n**工况原页示例**\n\n' + examples } },
        }
        continue
      }
    } catch {
      // A Markdown parsing failure must never interrupt a completed answer.
    }
    yield text === chunk.block.text ? chunk : { ...chunk, block: { ...chunk.block, text } }
  }
  if (pending) {
    yield pending.original
    yield* pending.usage
  }
}
