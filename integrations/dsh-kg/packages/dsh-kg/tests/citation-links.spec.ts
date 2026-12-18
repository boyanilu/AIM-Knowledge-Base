import {
  BlockAssembler, createAssistantMessage, createToolResultMessage, ToolCallId, type GenerateOptions, type StreamChunk,
} from '@deepseek-ai/dsh-llm'
import { SessionId } from '@deepseek-ai/dsh-session'
import { describe, expect, it, vi } from 'vitest'
import { AnswerFigures, type FigureHit } from '../src/local/answer-figures.ts'
import type { KgGateway } from '../src/local/gateway.ts'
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

async function settle(text: string, options = request(), figures?: AnswerFigures) {
  const delta = { type: 'text-delta', index: 0, text } as const
  const end = { type: 'block-end', index: 0, block: { type: 'text', text } } as const
  async function* stream(): AsyncIterable<StreamChunk> {
    yield delta
    yield end
  }
  const assembler = new BlockAssembler()
  for await (const chunk of linkCitations(options, stream, figures)) {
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

function illustrated(maxImagesPerMessage = 8) {
  const readImage = vi.fn<KgGateway['readImage']>(async ({ imageUrl }) => ({
    imageUrl, sourceId: 'kb', name: new URL(imageUrl).pathname.split('/').pop()!, data: new Uint8Array(4), mediaType: 'image/png',
  }))
  const figures = new AnswerFigures({
    imageLimits: {
      maxImageBytes: 1024, maxMessageImageBytes: 2048, maxImagesPerMessage,
      maxImageDimension: 1024, maxImagePixels: 1024, mediaTypes: ['image/png'],
    },
    saveImage: vi.fn().mockImplementation(async data => ({ ...data, bytes: 4 })),
    imageHostPath: image => 'C:\\My Files\\' + image.name,
  }, owner => ({ owner, gateway: { readImage } }))
  const remember = (href: string, hit: Omit<FigureHit, 'sourceId'>) =>
    figures.remember('http://localhost/api/v1', 'test', 'call', href, { sourceId: 'kb', ...hit })
  return { figures, readImage, remember }
}

const image = (name: string) => '/api/v1/sources/kb/assets/book.assets/images/' + name + '.png?publication=pub'

describe('illustrations from cited KG results', () => {
  it('keeps subfigures and their shared title before the repaired sources without fetching uncited hits', async () => {
    const { figures, readImage, remember } = illustrated()
    remember(first, { content: [
      '![](' + image('a') + ')', '(a)', '![图片][b]', '图 3-1 剖视图', '[b]: ' + image('b'),
    ].join('\n\n') })
    remember(second, { content: '![无关](' + image('other') + ')' })
    expect(readImage).not.toHaveBeenCalled()
    const answer = await settle('结论 [1]\n\n**出处**\n\n- ' + source, request(), figures)
    expect(readImage.mock.calls.map(([arg]) => arg.imageUrl)).toEqual(['a', 'b'].map(name => 'http://localhost' + image(name)))
    expect(answer).toBe([
      '结论 ' + inline, '![图 3-1 剖视图](<C:/My Files/a.png>)',
      '![图 3-1 剖视图](<C:/My Files/b.png>)', '[[1] 图 3-1 剖视图](' + first + ')', '**出处**', '- ' + source,
    ].join('\n\n'))
    expect(await settle(answer, request(), figures)).toBe(answer)
    expect(readImage).toHaveBeenCalledTimes(2)
  })

  it('prefers the complete matching figure over earlier panels when the cited hits exceed the budget', async () => {
    const { figures, readImage, remember } = illustrated()
    const panel = (name: string) => '![](' + image(name) + ')'
    remember(first, { content: [panel('a'), panel('b'), panel('c'), '图 1-1 展馆楼层导览', panel('overview'), '图 1-3 展馆位置'].join('\n\n') })
    remember(second, { content: [panel('d'), '(a)', panel('e'), '图 1-2 展馆的楼层分布'].join('\n\n') })
    const options = request()
    options.messages.unshift({ role: 'user', content: [{ type: 'text', text: '请介绍展馆各楼层分布。' }] })
    const result = await settle(inline + '[[2]](' + second + ')', options, figures)
    expect(readImage.mock.calls.map(([arg]) => arg.imageUrl)).toEqual(['d', 'e'].map(name => 'http://localhost' + image(name)))
    expect(result).toContain('[[2] 图 1-2 展馆的楼层分布](' + second + ')')
    expect(result).not.toContain('图 1-1')
  })

  it('deduplicates cited image hits, ignores foreign links and code, and tolerates missing images', async () => {
    const { figures, readImage, remember } = illustrated()
    const bad = [image('outside').replace('/kb/', '/other/'), 'https://example.org' + image('remote'),
      image('duplicate') + '&publication=two', image('unpublished').split('?')[0], 'file:///tmp/a.png']
    remember(first, { content: [
      '见图 1', '`![示例](' + image('code') + ')`', ...bad.map(url => '![](' + url + ')'),
      '![](' + image('missing') + ')', '![](' + image('same') + ')',
    ].join('\n\n') })
    remember(second, { imageUrl: 'http://localhost' + image('same') })
    remember(second, { imageUrl: image('new'), caption: '图 2](/bad)\n![标签' })
    readImage.mockRejectedValueOnce(new Error('gone'))
    const result = await settle(inline + '[[2]](' + second + ')', request(), figures)
    expect(readImage.mock.calls.map(([arg]) => arg.imageUrl)).toEqual(['missing', 'same', 'new'].map(name => 'http://localhost' + image(name)))
    expect(result.match(/<C:\/My Files\/\w+\.png>/gu)).toEqual(['<C:/My Files/same.png>', '<C:/My Files/new.png>'])
    expect(result).not.toContain('\n![标签')
    expect(result).not.toContain('http://')
  })

  it('honors the host image count and byte limits before requesting assets', async () => {
    const { figures, readImage, remember } = illustrated(1)
    remember(first, { content: '![](' + image('a') + ')\n\n![](' + image('b') + ')' })
    const answer = await settle(inline, request('kg_read'), figures)
    expect(readImage).toHaveBeenCalledTimes(1)
    expect(readImage.mock.calls[0]?.[0]).toEqual({ imageUrl: 'http://localhost' + image('a'), maxBytes: 1024 })
    expect(answer).toContain('a.png')
  })

  it('does not load images for another session, a follow-up, a text-only request or an illustrated answer', async () => {
    const { figures, readImage, remember } = illustrated()
    remember(first, { imageUrl: image('a') })
    const options = request()
    const user = (text: string): GenerateOptions['messages'][number] => ({ role: 'user', content: [{ type: 'text', text }] })
    for (const context of [
      { ...options, sessionId: SessionId('other') },
      { ...options, messages: [...options.messages, user('继续')] },
      { ...options, messages: [user('请只要文字，不要配图。'), ...options.messages] },
      request('other'),
    ]) expect(await settle(inline, context, figures)).toBe(inline)
    const existing = inline + '\n\n![已有](<C:/existing.png>)'
    expect(await settle(existing, options, figures)).toBe(existing)
    expect(readImage).not.toHaveBeenCalled()
  })
})
