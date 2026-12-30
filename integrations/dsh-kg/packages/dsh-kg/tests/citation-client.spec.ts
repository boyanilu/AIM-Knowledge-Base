import { readFile } from 'node:fs/promises'
import vm from 'node:vm'
import { describe, expect, it, vi } from 'vitest'
import { AIMPreview } from '../client-helpers.js'

const ref = 'c_M2cTL7jRwmNSye_5GN4sVg'
const href = `./.aim-citations/${ref}.aimref`
const address = AIMPreview.fileAddressFor('demo', 'C:/资料 文档', href)
const filename = '工程制图.pdf'
const location = { match: 'exact', startLine: 12, endLine: 13, heading: '剖视图' }
const data = { filename, location, hasPdf: true, hasOriginalMarkdown: false, path: 'C:/cache/工程制图.aim.md' }

async function client() {
  const source = await readFile(new URL('../client.js', import.meta.url), 'utf8')
  const effects: Array<() => () => void> = []
  const slots: Record<string, any> = {}
  let definition: any
  let renderer: any
  let entry: any
  const react = {
    createElement: (type: unknown, props: object, ...children: unknown[]) => ({ type, props, children }),
    useReducer: () => [0, vi.fn()], useState: (value: unknown) => [value, vi.fn()],
    useEffect: (fn: () => () => void) => effects.push(fn),
    useCallback: (fn: unknown) => fn, useMemo: (fn: () => unknown) => fn(), useRef: () => ({}),
  }
  const fetch = vi.fn().mockResolvedValue({ ok: true, json: async () => data })
  vm.runInNewContext(source, {
    window: { __ModuleLoader__: { load(value: unknown) { entry = value } } },
    requestAnimationFrame: (callback: () => void) => callback(),
    AIMPreview, fetch, URL, URLSearchParams, AbortController, document: { baseURI: 'dsh-app://app/' },
  })
  const ctx = {
    effect: (fn: () => void) => fn(),
    inject: (services: string[], fn: (scope: any) => void) => {
      if (services.every(name => name in ctx)) fn(ctx)
    },
    locale: { register: vi.fn(), bind: () => (key: string) => key },
    sidebarRightTabs: { register(value: unknown) { definition = value } },
    documentPreviews: { register(value: unknown) { renderer = value } },
    slots: {
      inject: (_: string, fn: () => void) => fn(),
      register: ({ name }: { name: string }, view: unknown) => { slots[name] = view },
    },
  }
  entry.factory((name: string) => name === 'react' ? react : { MarkdownText: 'markdown' }).apply(ctx)
  const tab = {
    contentId: address, visible: true, signal: new AbortController().signal, navigation: { revision: 1 },
    actions: { openResource: vi.fn(), close: vi.fn() },
  }
  const props = { sessionId: 'demo', useTabInfo: () => ({ tab }), t: ctx.locale.bind() }
  function read(text: string, startLine?: number, endLine = startLine, eof = true) {
    const params = startLine ? {
      line: endLine, aimCitation: { ref, ...data, location: { ...location, startLine, endLine } },
    } : {}
    return slots['sidebar.right.tab.document']({
      ...props, useTabInfo: () => ({ tab: { ...tab, navigation: { params, revision: 2 } } }),
      resourceAddress: AIMPreview.fileAddressFor('demo', undefined, data.path),
      content: { kind: 'text', pages: [{ offset: 1, lines: text.split('\n').length }], eof, text },
    }).children[2].children.map((part: any) => part?.children?.[0].props)
  }
  return { definition, renderer, slots, effects, fetch, tab, props, read, react }
}

describe('KG citation preview', () => {
  it('claims only session citation addresses and resolves the reference without submitting a file path', async () => {
    const { definition, renderer, slots, effects, fetch, props, tab } = await client()
    expect(definition.canOpen(address)).toBe(true)
    for (const unrelated of ['book.md', 'book.pdf', 'book.aimref', href.replace(ref, 'bad'), href + '?view=pdf']) {
      expect(definition.canOpen(new URL(unrelated, 'dsh-resource://file/session/demo/').href)).toBe(false)
    }
    expect(definition.canOpen(address.replace('session/demo/', 'absolute/'))).toBe(false)
    expect(renderer).toMatchObject({ extensions: ['aim.md'], loading: 'text-pages', sourceLines: true })
    slots['sidebar.right.pane.tab'](props)
    effects[0]!()
    await vi.waitFor(() => expect(tab.actions.close).toHaveBeenCalledOnce())
    expect(fetch.mock.calls[0]![0].href).toBe(`dsh-app://app/api/aim-kg/citation?sessionId=demo&ref=${ref}&view=markdown`)
    expect(tab.actions.openResource).toHaveBeenCalledWith(AIMPreview.fileAddressFor('demo', undefined, data.path), {
      replaceTab: true, params: { line: 13, aimCitation: { ref, filename, location, hasPdf: true, hasOriginalMarkdown: false } },
    })
  })

  it('loads one expanded formula, shows recovery advice, retries and releases pending or completed images', async () => {
    const { slots, props, tab, react, effects, fetch } = await client()
    const params = { aimCitation: { ref, ...data, formulaLabels: ['a', 'b'] } }
    const view = slots['sidebar.right.tab.document']({
      ...props, useTabInfo: () => ({ tab: { ...tab, navigation: { params, revision: 2 } } }),
      resourceAddress: AIMPreview.fileAddressFor('demo', undefined, data.path),
      content: { kind: 'text', pages: [{ offset: 1, lines: 1 }], eof: true, text: 'x' },
    })
    const header = view.children[1]
    const images = header.type(header.props).children.find((child: any) => child?.props?.citation)
    // Persist hook values for each rerender, running only explicitly mounted effects.
    const mount = (element: any) => {
      const state: unknown[] = []
      return () => {
        let cursor = 0
        react.useState = (initial: unknown) => {
          const i = cursor++
          if (!(i in state)) state[i] = initial
          return [state[i], (next: unknown) => { state[i] = next }]
        }
        return element.type(element.props)
      }
    }
    const controls = mount(images)
    const collapsed = controls()
    expect(collapsed.children.at(-1)).toBeFalsy()
    expect(fetch).not.toHaveBeenCalled()
    collapsed.children[0].props.onClick()
    const preview = mount(controls().children.at(-1))
    const advice = '引用记录不存在，请重新检索。'
    fetch.mockResolvedValueOnce(Response.json({ message: advice }, { status: 404 }))
    preview()
    const close = effects.at(-1)!()
    await vi.waitFor(() => expect(preview().children[0]).toBe(advice))
    expect(fetch.mock.calls[0]![0].href).toBe(`dsh-app://app/api/aim-kg/citation?sessionId=demo&ref=${ref}&view=formula&index=1`)
    preview().children[1].props.onClick()
    close()
    fetch.mockResolvedValueOnce(new Response('invalid', { status: 503 }))
    preview()
    const retry = effects.at(-1)!()
    await vi.waitFor(() => expect(preview().children[0]).toBe('formulaFailed'))
    preview().children[1].props.onClick()
    retry()
    fetch.mockResolvedValueOnce(new Response(new Uint8Array([1])))
    preview()
    const release = effects.at(-1)!()
    await vi.waitFor(() => expect(preview().children[1]?.props.src).toMatch(/^blob:/))
    const revoke = vi.spyOn(URL, 'revokeObjectURL')
    try {
      release()
      expect(revoke).toHaveBeenCalledWith(preview().children[1].props.src)
    } finally {
      revoke.mockRestore()
    }
    controls().children[1].props.onChange({ target: { value: '2' } })
    const next = mount(controls().children.at(-1))
    fetch.mockImplementationOnce(() => new Promise(() => undefined))
    next()
    const cancel = effects.at(-1)!()
    expect(fetch.mock.calls.at(-1)![0].searchParams.get('index')).toBe('2')
    cancel()
    expect(fetch.mock.calls.at(-1)![1].signal.aborted).toBe(true)
  })

  it('rejects cross-session links and discards a late resolution after navigation', async () => {
    const { slots, effects, fetch, props, tab } = await client()
    slots['sidebar.right.pane.tab']({ ...props, sessionId: 'other' })
    effects[0]!()
    expect(fetch).not.toHaveBeenCalled()
    slots['sidebar.right.pane.tab'](props)
    const abort = effects[1]!()
    abort()
    await new Promise(resolve => setTimeout(resolve, 0))
    expect(tab.actions.openResource).not.toHaveBeenCalled()
  })

  it('follows layout shifts during a jump until the images finish or the reader scrolls', async () => {
    const { slots, props } = await client()
    const scrollportRef = vi.fn()
    const view = slots['sidebar.right.tab.document']({
      ...props, scrollportRef, resourceAddress: AIMPreview.fileAddressFor('demo', undefined, data.path),
      content: { kind: 'text', pages: [{ offset: 1, lines: 1 }], eof: true, text: '正文' },
    })
    const reader = view.children[2].props
    const image = { tagName: 'IMG', complete: false }
    let citationTop = 240
    const node = {
      isConnected: true, scrollTop: 0, clientHeight: 600, getBoundingClientRect: () => ({ top: 0 }),
      querySelectorAll: () => [image],
      querySelector: () => ({ dataset: { aimMatch: '-1' }, querySelectorAll: () => [],
        getBoundingClientRect: () => ({ top: citationTop - node.scrollTop }) }),
    }
    reader.ref(node)
    const { revealLine } = scrollportRef.mock.calls[0]![1]
    revealLine()
    const first = node.scrollTop
    citationTop += 800
    image.complete = true
    reader.onLoadCapture({ target: image })
    expect(node.scrollTop).toBe(first + 800)
    citationTop += 120
    reader.onLoadCapture({ target: image })
    expect(node.scrollTop).toBe(first + 800)
    image.complete = false
    revealLine()
    const second = node.scrollTop
    reader.onWheel()
    citationTop += 800
    image.complete = true
    reader.onLoadCapture({ target: image })
    expect(node.scrollTop).toBe(second)
  })

  it('preserves literal examples and HTML text, and escapes remote images before DSH can load them', async () => {
    const { slots, props } = await client()
    const example = '![示意图](https://example.org/picture.png)'
    const prose = ['<table><tr><td>剖视图</td></tr></table>', '', '`' + example + '`', '', '```md', example, '```', ''].join('\n')
    // DSH parses the first backtick inside TeX while GFM considers the
    // following image to be in code. The renderer must not fetch that URL.
    const ambiguous = '\\( ` \\) ' + example + ' `'
    const view = slots['sidebar.right.tab.document']({
      ...props, resourceAddress: AIMPreview.fileAddressFor('demo', undefined, data.path),
      content: { kind: 'text', pages: [{ offset: 1, lines: 11 }], eof: true, text: prose + '\n' + example + '\n\n' + ambiguous },
    })
    const markdown = view.children[2].children[0].children[0].props
    expect(markdown.omitHtml).toBeFalsy()
    expect(markdown.text).toBe(prose + '\n!\\[示意图](https://example.org/picture.png)\n\n' + ambiguous.replace('![', '!\\['))
  })

  it('repairs neighboring equations before selecting a range in original source lines', async () => {
    const { read } = await client()
    const source = ['$$', 'A=1', '$$$$', 'B=2', '$$$$', 'C=3', '$$', '', 'After.', '', 'Next.'].join('\r\n')
    const [before, hit, after] = read(source, 4, 7)
    expect(before.text.trim()).toBe('$$\r\nA=1\r\n$$')
    expect(hit.text).toBe('$$\r\nB=2\r\n$$\r\n\r\n$$\r\nC=3\r\n$$')
    expect(after.text.trim()).toBe('After.\r\n\r\nNext.')
    expect(read(source, 3, 5)[1].text).toBe('$$\r\nB=2\r\n$$')
    expect(read(source, 5)[1].text).toBe(hit.text)
    expect(read(source, 9)[1].text).toBe('After.')
    expect(read(source)[0].text).toBe(before.text + hit.text + after.text)
  })

  it('waits for the source page and keeps incomplete math, long fences and examples literal', async () => {
    const { read } = await client()
    const pair = '$$\na\n$$$$\nb\n$$'
    const examples = ['```md', pair, '```', '', '$$$$\nx\n$$$$', '', '`$$$$`', ''].join('\n')
    const partial = examples + '$$\na\n$$$$'
    expect(read(partial)[0].text).toBe(partial)
    const target = partial.split('\n').length + 1
    const waiting = read(partial, target - 3, target + 1, false)
    expect(waiting[0].streaming).toBe(true)
    expect(waiting[1]).toBeUndefined()
    const [before, hit] = read(examples + pair, target)
    expect(before.text).toBe(examples + '$$\na\n$$\n\n')
    expect(hit.text).toBe('$$\nb\n$$')
  })

  it('retains distinct trailing equation labels and collapses an exact duplicate only in display math', async () => {
    const { read } = await client()
    const labels = String.raw`\tag {2.6-7}\tag{2.6-17}`
    expect(read('$$\nx' + labels + '\n$$', 2)[1].text).toBe('$$\nx\\tag*{(2.6-7)\\quad(2.6-17)}\n$$')
    const text = ['$$', 'a' + labels, '$$$$', 'b\\tag{2}\\tag{2}', '$$', '', '`' + labels + '`'].join('\n')
    expect(read(text)[0].text).toBe([
      '$$', 'a\\tag*{(2.6-7)\\quad(2.6-17)}', '$$', '', '$$', 'b\\tag{2}', '$$', '', '`' + labels + '`',
    ].join('\n'))
  })

  it('keeps a table intact and passes the citation line only to source views', async () => {
    const { slots, props, tab, fetch } = await client()
    const image = `./images/${'a'.repeat(64)}.png`
    const params = { line: 13, aimCitation: { ref, ...data, hasOriginalMarkdown: true } }
    const view = slots['sidebar.right.tab.document']({
      ...props, useTabInfo: () => ({ tab: { ...tab, navigation: { params, revision: 2 } } }),
      resourceAddress: AIMPreview.fileAddressFor('demo', undefined, data.path),
      content: { kind: 'text', pages: [{ offset: 1, lines: 14 }], eof: true,
        text: '$$\na\n$$$$\nb\n$$\n\n# 图表\n\n| 类型 | 数值 |\n|---|---|\n| 甲 | 1 |\n| 乙 | 2 |\n\n'
          + `![图](${image}) ![远程](https://example.org/a.png) ![相对](../logo.png)` },
    })
    const [, header, article] = view.children
    const hit = article.children[1]
    expect(hit.props['data-aim-match']).toBe(2)
    const markdown = hit.children[0].props
    expect(markdown.text).toBe('| 类型 | 数值 |\n|---|---|\n| 甲 | 1 |\n| 乙 | 2 |')
    expect(article.children[2].children[0].props.text).toContain(
      `![图](${image}) !\\[远程](https://example.org/a.png) !\\[相对](../logo.png)`,
    )
    expect(markdown.pathImages.resolve(image)).toContain('dsh-app://app/api/file?')
    expect(markdown.pathImages.resolve('../logo.png')).toBeUndefined()
    const controls = header.type(header.props)
    const source = controls.children.find((child: any) => child?.children?.includes('source'))
    fetch.mockResolvedValueOnce({ ok: true, json: async () => ({ ...data, path: 'C:/cache/document.md.txt' }) })
    await source.props.onClick()
    expect(tab.actions.openResource).toHaveBeenCalledWith(expect.stringContaining('document.md.txt'), { replaceTab: false, params: { line: 12 } })
    const original = controls.children.find((child: any) => child?.children?.includes('original'))
    fetch.mockResolvedValueOnce({ ok: true, json: async () => ({ ...data, path: 'C:/cache/document.original.md.txt' }) })
    await original.props.onClick()
    expect(tab.actions.openResource).toHaveBeenCalledWith(expect.stringContaining('original.md.txt'), { replaceTab: false, params: { line: 12 } })
    const pdf = controls.children.find((child: any) => child?.children?.includes('pdf'))
    fetch.mockResolvedValueOnce({ ok: true, json: async () => ({ ...data, path: 'C:/cache/original.pdf' }) })
    await pdf.props.onClick()
    expect(tab.actions.openResource).toHaveBeenCalledWith(expect.stringContaining('original.pdf'), { replaceTab: false, params: {} })
  })
})
