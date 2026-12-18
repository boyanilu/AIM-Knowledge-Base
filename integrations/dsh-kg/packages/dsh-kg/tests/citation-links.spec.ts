import {
  BlockAssembler, createAssistantMessage, createToolResultMessage, ToolCallId, type GenerateOptions, type StreamChunk,
} from '@deepseek-ai/dsh-llm'
import { SessionId } from '@deepseek-ai/dsh-session'
import { describe, expect, it } from 'vitest'
import { linkCitations } from '../src/local/citation-links.ts'
import { renderCitation } from '../src/tools/output.ts'

const first = './.aim-citations/c_M2cTL7jRwmNSye_5GN4sVg.aimref'
const second = './.aim-citations/c_UX1D4OTXCp9eXhg_P6dy7A.aimref'
const inline = `[[1]](${first})`
const source = `[[1] 《指南》第一章](${first})`

function request(name = 'kg_search', hrefs = [first, second]): GenerateOptions {
  const id = ToolCallId('call')
  const source = { provider: 'local', model: 'test' }
  const text = hrefs.map(citationHref => renderCitation({ citationHref })).join('\n')
  return {
    ...source, sessionId: SessionId('test'),
    messages: [
      createAssistantMessage({ source, content: [{ type: 'tool-call', id, name, arguments: '{}' }] }),
      createToolResultMessage({ callId: id, isError: false, content: [{ type: 'text', text }] }),
    ],
  }
}

async function settle(text: string, options = request()) {
  const delta = { type: 'text-delta', index: 0, text } as const
  const end = { type: 'block-end', index: 0, block: { type: 'text', text } } as const
  async function* stream(): AsyncIterable<StreamChunk> {
    yield delta
    yield end
  }
  const assembler = new BlockAssembler()
  for await (const chunk of linkCitations(options, stream)) {
    if (chunk.type === 'text-delta') expect(chunk).toBe(delta)
    assembler.push(chunk)
  }
  expect(end.block.text).toBe(text)
  const block = assembler.blocks()[0]
  if (block?.type !== 'text') throw new Error('Missing final text')
  return block.text
}

describe('KG citation links in a settled answer', () => {
  it('links the entire plain source entry using the repeated inline link', async () => {
    const body = `结论一。${inline}\n\n结论二。${inline}\n\n**出处：**\n\n`
    const result = await settle(body + '- [1] 《指南》第一章\n- [3] 未提供链接')
    expect(result).toBe(body + `- ${source}\n- [3] 未提供链接`)
    expect(await settle(result)).toBe(result)
  })

  it('binds adjacent and repeated numbers independently, even when the source list comes last', async () => {
    const sources = `\n\n### 出处\n\n- ${source}\n- [[2] 同书第二章](${second})`
    const result = await settle('要点。[1][2]\n\n补充。[2][1]' + sources, request('kg_search', [second, first]))
    expect(result).toBe(`要点。${inline}[[2]](${second})\n\n补充。[[2]](${second})${inline}` + sources)
  })

  it('repairs mixed directions in a table and plain source lines without changing line endings', async () => {
    const table = '| 项目 | 依据 |\r\n| --- | --- |\r\n| 分类 | '
    const last = `[2] 同书第二章`
    const input = `${table}${inline}[2] |\r\n\r\n出处\r\n[1] 《指南》第一章  \r\n[${last}](${second})`
    expect(await settle(input)).toBe(`${table}${inline}[[2]](${second}) |\r\n\r\n出处\r\n${source}  \r\n[${last}](${second})`)
  })

  it('preserves code, formulas, quotations, escaped brackets, images and unrelated links', async () => {
    const examples = [
      '`[1]` and \\[1] and $x[1]$ and \\(v[1]\\) and \\[a[1]\\]',
      '> 原文 [1]', '```ts\narray[1]\n```', '![1](image.png) [see [1]](https://example.org)',
    ].join('\n\n')
    const input = `${examples}\n\n结论 [1]\n\n${source}`
    expect(await settle(input, request('kg_read', [first]))).toBe(`${examples}\n\n结论 ${inline}\n\n${source}`)
  })

  it('never infers a target from rank, another tool, an unknown link or conflicting labels', async () => {
    const input = `结论 [1]\n\n${source}`
    for (const options of [request('unrelated'), request('kg_search', [second]), { ...request(), messages: [] }]) {
      expect(await settle(input, options)).toBe(input)
    }
    for (const text of [`结论 [1] [2]\n\n${inline} [[1]](${second})`, `${input}\n\n[1](https://example.org)`, '结论 [1][2]']) {
      expect(await settle(text)).toBe(text)
    }
  })
})
