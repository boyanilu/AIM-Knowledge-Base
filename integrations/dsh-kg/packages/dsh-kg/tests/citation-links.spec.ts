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
  const text = name === 'kg_search_pcd'
    ? JSON.stringify({ hits: hrefs.map((citation_href, i) => ({ citation_href, code: 'PCD-T1-B', page: 1, row_no: i + 4 })) })
    : hrefs.map(citationHref => renderCitation({ citationHref })).join('\n')
  return {
    ...source, sessionId: SessionId('test'),
    messages: [
      createAssistantMessage({ source, content: [{ type: 'tool-call', id, name, arguments: '{}' }] }),
      createToolResultMessage({ callId: id, isError: false, content: [{ type: 'text', text }] }),
    ],
  }
}

async function settle(text: string, options = request(), figures?: AnswerFigures, kind: 'tool-calls' | 'stop' = 'stop') {
  const delta = { type: 'text-delta', index: 0, text } as const
  const end = { type: 'block-end', index: 0, block: { type: 'text', text } } as const
  async function* stream(): AsyncIterable<StreamChunk> {
    yield delta
    yield end
    yield { type: 'finish', reason: { kind } }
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
  it('repairs spaced PCD destinations in tables and sources without appending fallback rows', async () => {
    const options = request('kg_search_pcd')
    const expected = `| 原页 |\r\n| --- |\r\n| ${inline}[[2]](${second}) |\r\n\r\n- ${source}\r\n- [[2] 第 5 行](${second})`
    const broken = expected.replaceAll('](./', '](. /')
    expect(await settle(broken, options)).toBe(expected)
    expect(await settle(expected, options)).toBe(expected)
  })

  it('uses the repaired target to complete repeated markers and leaves unavailable destinations alone', async () => {
    const broken = source.replace('./', '. /')
    const input = `正文 [1]\n\n- ${broken}`
    expect(await settle(input, request('kg_read', [first]))).toBe(`正文 ${inline}\n\n- ${source}`)
    for (const options of [request('kg_search', [second]), request('unrelated'), { ...request(), messages: [] }]) {
      expect(await settle(input, options)).toBe(input)
    }
  })

  it('does not rewrite quoted examples, code, math, images, bare paths or modified targets', async () => {
    const path = first.replace('./', '. /')
    const broken = `[原页](${path})`
    const examples = [
      `> ${broken}`, '`' + broken + '`', '```md\n' + broken + '\n```',
      `$${broken}$`, `!${broken}`, `\\${broken}`, path, `[原页](${path}?view=pdf)`,
    ].join('\n\n')
    expect(await settle(`${examples}\n\n${broken}`)).toBe(`${examples}\n\n[原页](${first})`)
  })

  it('adds current PCD examples only to a final answer without references', async () => {
    const options = request('kg_search_pcd')
    const result = options.messages[1]!
    if (result.role !== 'tool') throw new Error('expected tool result')
    const answer = await settle('共 12 行工况。', options)
    expect(answer).toContain(`[PCD-T1-B · 第 1 页 · 工况 4](${first})`)
    expect(answer).toContain(`[PCD-T1-B · 第 1 页 · 工况 5](${second})`)
    expect(await settle(answer, options)).toBe(answer)
    const partial = `| [第 5 行](${second}) |`
    expect(await settle(partial, options)).toBe(partial)
    expect(await settle('继续查询。', options, undefined, 'tool-calls')).toBe('继续查询。')
    options.messages.push(options.messages[0]!, {
      ...result, content: [{ type: 'text', text: '{"hits":[]}' }],
    })
    expect(await settle('无命中。', options)).toBe('无命中。')
    options.messages.splice(2)
    options.messages.push({ role: 'user', content: [{ type: 'text', text: '另外一个问题' }] })
    expect(await settle('无命中。', options)).toBe('无命中。')
  })

  it('links the entire plain source entry using the repeated inline link', async () => {
    const body = `结论一。${inline}\n\n结论二。${inline}\n\n**出处：**\n\n`
    const result = await settle(body + '- [1] 《指南》第一章\n- [3] 未提供链接')
    expect(result).toBe(body + `- ${source}\n- [3] 未提供链接`)
    expect(await settle(result)).toBe(result)
  })

  it('loads just the panel the model copies from a group, using its cited source', async () => {
    const { figures, readImage, remember } = illustrated()
    const panel = '![](' + image('b') + ')'
    remember(first, { content: ['![](' + image('a') + ')', '(a)', panel, '图 3-1 剖视图'].join('\n\n') })
    remember(second, { imageUrl: image('b'), caption: '重复命中' })
    const answer = await settle(inline + '\n\n' + panel, request(), figures)
    expect(readImage.mock.calls.map(([arg]) => arg.imageUrl)).toEqual(['http://localhost' + image('b')])
    expect(answer).toContain('[[1] 图 3-1 剖视图](' + first + ')')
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

function asked(question: string, tool = 'kg_search') {
  const options = request(tool)
  options.messages.unshift({ role: 'user', content: [{ type: 'text', text: question }] })
  return options
}

describe('illustrations chosen by the model', () => {
  it('leaves a text answer alone even when cited chunks contain figures with matching words or numbers', async () => {
    const { figures, readImage, remember } = illustrated()
    remember(first, { content: '![](' + image('flow') + ')\n\n图2.2-4 装配流程图\n\n## 2.2.4 弹簧运动方程' })
    remember(second, { content: '弹簧运动方程\n\n## 2.3 曲柄设计\n\n![](' + image('shape') + ')\n\n图 2.3-1 曲柄运动方程' })
    const answer = '## 出处\n\n引言' + inline + '\n\n## 运动方程（式 2.2-4）\n\n说明[[2]](' + second + ')\n\n## 出处\n\n- ' + source
    expect(await settle(answer, asked('查找弹簧运动方程'), figures)).toBe(answer)
    expect(readImage).not.toHaveBeenCalled()
  })

  it('uses the selected image at its original position even without a keyword match', async () => {
    const { figures, readImage, remember } = illustrated()
    const choices = remember(first, { content: '![展馆入口](' + image('wrong') + ')\n\n![底层平面图](' + image('right') + ')' })
    const offered = renderCitation({ citationHref: first, figureMarkdown: choices })
    expect(offered).toContain('figure_markdown: ![底层平面图](aim-figure:')
    const input = ['从南门进入 [1]', choices[1], '再向左转。', '## 出处', '- ' + source].join('\n\n')
    const result = await settle(input, asked('从展馆入口怎么走？'), figures)
    expect(readImage.mock.calls.map(([arg]) => arg.imageUrl)).toEqual(['http://localhost' + image('right')])
    expect(result).toBe(['从南门进入 ' + inline, '![底层平面图](<C:/My Files/right.png>)',
      '[[1] 底层平面图](' + first + ')', '再向左转。', '## 出处', '- ' + source].join('\n\n'))
  })

  it('keeps panels together with one clickable caption and deduplicates repeated selections', async () => {
    const { figures, readImage, remember } = illustrated()
    const choices = remember(first, { content: [
      '![](' + image('a') + ')', '(a)', '![图片][b]', '图 3-1 剖视图', '[b]: ' + image('b'),
    ].join('\n\n') })
    expect(choices).toHaveLength(1)
    expect(readImage).not.toHaveBeenCalled()
    const answer = await settle([inline, choices[0], choices[0]].join('\n\n'), request('kg_read'), figures)
    expect(readImage.mock.calls.map(([arg]) => arg.imageUrl)).toEqual(['a', 'b'].map(name => 'http://localhost' + image(name)))
    expect(answer.trim()).toBe([inline, '![图 3-1 剖视图](<C:/My Files/a.png>)',
      '![图 3-1 剖视图](<C:/My Files/b.png>)', '[[1] 图 3-1 剖视图](' + first + ')'].join('\n\n'))
    expect(await settle(answer, request(), figures)).toBe(answer)
    expect(readImage).toHaveBeenCalledTimes(2)
  })

  it('allows the original image Markdown alongside unrelated local images and follows model order', async () => {
    const { figures, readImage, remember } = illustrated()
    const original = '![导览](' + image('map') + ')'
    remember(first, { content: original })
    const [choice] = remember(second, { imageUrl: image('door'), caption: '入口' })
    const local = '![已有](<C:/existing.png>)'
    const answer = await settle([choice, local, original].join('\n\n'), request(), figures)
    expect(readImage.mock.calls.map(([arg]) => arg.imageUrl)).toEqual(['door', 'map'].map(name => 'http://localhost' + image(name)))
    expect(answer).toBe(['![入口](<C:/My Files/door.png>)', '[入口](' + second + ')', local,
      '![导览](<C:/My Files/map.png>)', '[导览](' + first + ')'].join('\n\n'))
  })

  it('ignores forged references, code and untrusted URLs and falls back to a caption for missing assets', async () => {
    const { figures, readImage, remember } = illustrated()
    const bad = [image('outside').replace('/kb/', '/other/'), 'https://example.org' + image('remote'),
      image('duplicate') + '&publication=two', image('unpublished').split('?')[0], 'file:///tmp/a.png']
    const choices = remember(first, { content: [
      '见图 1', '`![楼层分布](' + image('code') + ')`', ...bad.map(url => '![楼层分布](' + url + ')'),
      '![楼层分布](' + image('missing') + ')',
    ].join('\n\n') })
    expect(choices).toHaveLength(1)
    const [item] = remember(second, { imageUrl: image('new'), caption: '图 2 楼层分布](/bad)\n![标签' })
    readImage.mockRejectedValueOnce(new Error('gone'))
    const example = '`' + item + '`'
    const result = await settle([inline, example, '![伪造](aim-figure:fake)', choices[0], item].join('\n\n'), request(), figures)
    expect(readImage.mock.calls.map(([arg]) => arg.imageUrl)).toEqual(['missing', 'new'].map(name => 'http://localhost' + image(name)))
    expect(result).toContain(example)
    expect(result).toContain('[[1] 楼层分布](' + first + ')')
    expect(result).toContain('<C:/My Files/new.png>')
    expect(result).not.toContain('aim-figure:fake')
    expect(result).not.toContain('\n![标签')
    expect(result).not.toContain('http://')
  })

  it('honors the host image count and byte limits before requesting assets', async () => {
    const { figures, readImage, remember } = illustrated(1)
    const choices = remember(first, { content: '![Floor plan](' + image('a') + ')\n\n![Floor plan](' + image('b') + ')' })
    const answer = await settle([inline, ...choices].join('\n\n'), request('kg_read'), figures)
    expect(readImage).toHaveBeenCalledTimes(1)
    expect(readImage.mock.calls[0]?.[0]).toEqual({ imageUrl: 'http://localhost' + image('a'), maxBytes: 1024 })
    expect(answer).toContain('a.png')
    expect(answer).not.toContain('aim-figure:')
  })

  it('does not load a selected image from another session, a previous turn or an unrelated tool', async () => {
    const { figures, readImage, remember } = illustrated()
    const [choice] = remember(first, { imageUrl: image('a'), caption: '展厅平面图' })
    const options = asked('展厅平面图')
    const followUp: GenerateOptions['messages'][number] = { role: 'user', content: [{ type: 'text', text: '继续' }] }
    for (const context of [
      { ...options, sessionId: SessionId('other') },
      { ...options, messages: [...options.messages, followUp] },
      request('kg_search', [second]), request('other'),
    ]) expect(await settle(inline + choice, context, figures)).toBe(inline)
    expect(readImage).not.toHaveBeenCalled()
  })
})
