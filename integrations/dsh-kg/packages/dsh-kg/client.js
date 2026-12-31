window.__ModuleLoader__.load({
  id: '@aimlab/dsh-kg',
  factory(require) {
    const React = require('react')
    const h = React.createElement

    function ImageAttachment({ attachment, label, loadImage }) {
      const [src, setSrc] = React.useState(() => loadImage.peek?.(attachment) ?? null)
      const [failed, setFailed] = React.useState(false)
      React.useEffect(() => {
        let active = true
        setFailed(false)
        loadImage(attachment).then(url => {
          if (active) setSrc(url)
        }).catch(() => {
          if (active) setFailed(true)
        })
        return () => { active = false }
      }, [attachment, loadImage])
      if (failed) return h('div', { role: 'status' }, 'Image unavailable')
      if (src === null) return h('div', { role: 'status' }, 'Loading image…')
      return h('img', {
        src,
        alt: label,
        onError: () => setFailed(true),
        style: { display: 'block', maxWidth: '100%', maxHeight: '480px', objectFit: 'contain' },
      })
    }

    function ImageToolView(props) {
      if (props.phase !== 'result') return h('div', null, 'Read KG image')
      const content = Array.isArray(props.block.content) ? props.block.content : []
      const text = content.filter(part => part?.type === 'text').map(part => part.text).join('\n')
      if (props.block.isError) return h('div', { role: 'alert' }, text || 'KG image request failed')
      const images = content.filter(part => part?.type === 'image' && part.attachment?.attachmentId)
      if (images.length === 0) return h('div', null, text || 'No image returned')
      return h('figure', { style: { margin: '8px 0' } }, [
        h('div', { key: 'title', style: { marginBottom: '6px', fontWeight: 500 } }, 'Read KG image'),
        ...images.map((part, index) => h(ImageAttachment, {
          key: part.attachment.attachmentId || index,
          attachment: part.attachment,
          label: text || part.attachment.name || 'KG image',
          loadImage: props.loadImage,
        })),
        text ? h('figcaption', { key: 'caption', style: { marginTop: '6px', whiteSpace: 'pre-wrap' } }, text) : null,
      ])
    }

    const NS = 'aimCitation'
    const CITATION = '@aimlab/dsh-kg/citation'
    const MARKDOWN = '@aimlab/dsh-kg/markdown'
    const messages = {
      zh: {
        formula: '查看公式原图', hideFormula: '收起公式原图', selectFormula: '选择本片段中的公式',
        formulaAlt: '本片段第 {index} 个公式的原图', formulaLoading: '正在读取公式原图…', formulaFailed: '无法获取该公式的原图，请核对原件。',
        title: '知识库原文', readOnly: '只读', loading: '正在读取原文…', failed: '原文暂时无法打开，请检查知识库连接。', retry: '重试',
        source: '源码', pdf: '原始 PDF', original: '原始 Markdown', section: '章节', document: '全文',
        line: '第 {range} 行', lines: '第 {range} 行', locate: '回到引用', copy: '复制', copied: '已复制', footnotes: '脚注',
      },
      en: {
        formula: 'View original formula', hideFormula: 'Hide original formula', selectFormula: 'Select a formula in this passage',
        formulaAlt: 'Original image of formula {index} in this passage', formulaLoading: 'Loading formula image…', formulaFailed: 'This formula image is unavailable. Check the original document.',
        title: 'Knowledge base', readOnly: 'Read-only', loading: 'Opening document…', failed: 'Could not open the document. Check the knowledge base connection.', retry: 'Retry',
        source: 'Source', pdf: 'Original PDF', original: 'Original Markdown', section: 'Section', document: 'Full text',
        line: 'Line {range}', lines: 'Lines {range}', locate: 'Go to citation', copy: 'Copy', copied: 'Copied', footnotes: 'Footnotes',
      },
    }

    // A chat file link is resolved against the viewed session's working
    // directory. Only the opaque identifier ever goes to the host.
    function citationOf(address) {
      const file = AIMPreview.parseFileAddress(address)
      if (file?.scope !== 'session' || /[?#]/.test(address)) return
      const match = /(?:^|\/)\.aim-citations\/(c_[\w-]{22})\.aimref$/.exec(file.path)
      if (match) return { sessionId: file.sessionId, ref: match[1] }
    }

    async function openCitation(tab, sessionId, ref, view, signal, t) {
      const url = new URL('api/aim-kg/citation', document.baseURI)
      url.search = new URLSearchParams({ sessionId, ref, view }).toString()
      const response = await fetch(url, { signal, redirect: 'error', cache: 'no-store', headers: { accept: 'application/json' } })
        .catch(() => null)
      const result = await response?.json().catch(() => null)
      if (signal.aborted || tab.signal.aborted) return
      if (!response?.ok || !result?.path) throw new Error(result?.message || t('failed'))

      const { path, filename, location, hasOriginalMarkdown, hasPdf, formulaLabels } = result
      const address = AIMPreview.fileAddressFor(sessionId, undefined, path)
      const markdown = view === 'markdown'
      // DSH loads text pages through params.line before calling revealLine.
      // Wait for the entire excerpt in Markdown. Source tabs jump to its start.
      const line = (markdown && location?.endLine) || location?.startLine
      const params = {}
      if (view !== 'pdf' && Number.isSafeInteger(line) && line > 0) params.line = line
      // Keep the file address stable across citations. The navigation payload
      // belongs to this opening only, and carries the whole range for markup.
      if (markdown) params.aimCitation = { ref, filename, location, hasOriginalMarkdown, hasPdf, ...(formulaLabels ? { formulaLabels } : {}) }
      tab.actions.openResource(address, { replaceTab: markdown, params })
      // A reveal reuses the document tab without replacing the interim tab.
      if (markdown && !tab.signal.aborted) tab.actions.close()
    }

    function CitationTab({ sessionId, useTabInfo, t }) {
      const { tab } = useTabInfo()
      const [attempt, retry] = React.useReducer(value => value + 1, 0)
      const [error, setError] = React.useState('')
      React.useEffect(() => {
        if (!tab.visible) return
        const citation = citationOf(tab.contentId)
        if (!citation || citation.sessionId !== sessionId) {
          setError(t('failed'))
          return
        }
        const controller = new AbortController()
        setError('')
        openCitation(tab, sessionId, citation.ref, 'markdown', controller.signal, t).catch(reason => {
          if (!controller.signal.aborted) setError(reason.message || t('failed'))
        })
        return () => controller.abort()
      }, [sessionId, tab.contentId, tab.visible, tab.navigation.revision, attempt])
      return h('div', {
        role: error ? 'alert' : 'status',
        style: { display: 'grid', justifyItems: 'center', alignContent: 'center', padding: 24, gap: 12,
          flex: 1, fontSize: 14, color: 'var(--dsw-alias-label-secondary)' },
      }, error || t('loading'), error && h('button', {
        type: 'button', onClick: retry, style: { cursor: 'pointer', color: 'var(--dsw-alias-link)' },
      }, t('retry')))
    }

    // Split only between top-level blocks. Tables, lists, fenced code and math
    // can span many source lines, including the boundary between text pages.
    function excerpt({ text, joins }, startLine, endLine = startLine) {
      if (!startLine) return { before: text }
      // A joined source line becomes a closing fence, a blank and an opening
      // fence. At a range boundary select the fence on the inside of the hit.
      const single = startLine === endLine
      const line = startLine + 2 * joins.filter(n => single ? n < startLine : n <= startLine).length
      const lastLine = endLine + 2 * joins.filter(n => single ? n <= endLine : n < endLine).length
      const { children } = AIMPreview.fromMarkdown(text)
      const selected = children.filter(node => node.position.end.line >= line && node.position.start.line <= lastLine)
      if (!selected.length) return { before: text }
      const first = selected[0]
      const start = text.lastIndexOf('\n', first.position.start.offset - 1) + 1
      const end = selected.at(-1).position.end.offset
      // DOM list items and table rows follow the corresponding nodes in
      // pre-order, even when the cited item lives inside a nested list.
      const rows = []
      function collect(node) {
        if (node.type === 'tableRow' || node.type === 'listItem') rows.push(node)
        node.children?.forEach(collect)
      }
      if (first.type === 'table' || first.type === 'list') collect(first)
      const row = rows.findLastIndex(item => item.position.start.line <= line)
      const references = children.filter(node => node.type === 'definition' || node.type === 'footnoteDefinition')
        .map(node => text.slice(node.position.start.offset, node.position.end.offset))
      return {
        before: text.slice(0, start), selected: text.slice(start, end), after: text.slice(end), row,
        definitions: references.length ? '\n\n' + references.join('\n\n') : '',
      }
    }

    function reveal(scrollport, animate) {
      const match = scrollport?.querySelector('[data-aim-match]')
      if (!match) return
      const row = match.querySelectorAll('tr,li')[Number(match.dataset.aimMatch)]
      const target = row || match
      const offset = target.getBoundingClientRect().top - scrollport.getBoundingClientRect().top
      scrollport.scrollTop += offset - Math.min(scrollport.clientHeight * 0.18, 108)
      if (animate) target.animate?.(
        [{ backgroundColor: 'color-mix(in srgb, var(--dsw-alias-link) 18%, transparent)' }, { backgroundColor: 'transparent' }],
        { duration: 1400, easing: 'ease-out' },
      )
    }

    function citationImages(address) {
      const file = AIMPreview.parseFileAddress(address)
      if (file?.scope !== 'session') return
      const directory = file.path.slice(0, file.path.lastIndexOf('/') + 1)
      return {
        resolve: value => /^\.\/images\/[a-f0-9]{64}\.(?:png|jpg|webp|gif)$/.test(value)
          ? AIMPreview.fileMediaUrl(document.baseURI, directory + value.slice(2)) : undefined,
      }
    }

    // MarkdownText accepts remote images before consulting pathImages. Only
    // pass through the exact inline form emitted by the host, even if our
    // Markdown grammars disagree about references, GFM tables or math.
    function safeImages(text) {
      const unsafe = /!\[(?!(?:[^\\[\]\r\n]|\\.)*\]\(\.\/images\/[a-f0-9]{64}\.(?:png|jpg|webp|gif)\))/gu
      if (!unsafe.test(text)) return text
      // Keep literal code examples intact. DSH's custom TeX grammar can
      // consume a code delimiter that ordinary GFM treats as an opener. A
      // span after a possible TeX opener is therefore not a safe exemption.
      const math = text.search(/\$|\\(?:\(|\[)/u)
      const code = []
      function collect(node) {
        if (math >= 0 && node.position.start.offset >= math) return
        if (node.type === 'code' || node.type === 'inlineCode') code.push(node.position)
        else node.children?.forEach(collect)
      }
      collect(AIMPreview.fromMarkdown(text))
      let i = 0
      return text.replace(unsafe, (prefix, offset) => {
        while (i < code.length && code[i].end.offset <= offset) i++
        return i < code.length && code[i].start.offset <= offset ? prefix : '!\\['
      })
    }

    const styles = `
      .aim-kg-document {
        display:flex; flex-direction:column; height:100%; min-height:0; min-width:0;
        font-family:var(--dsw-font,system-ui); white-space:normal;
      }
      .aim-kg-header {
        display:flex; flex-wrap:wrap; align-items:center; gap:6px 8px; padding:10px 16px;
        border-bottom:1px solid var(--dsw-alias-border-l3); color:var(--dsw-alias-label-secondary);
        font-size:13px; line-height:1.5;
      }
      .aim-kg-title {display:flex; align-items:center; flex:1 0 100%; gap:5px; min-width:0; font-size:12px}
      .aim-kg-file {flex:1; font-size:14px; font-weight:600; color:var(--dsw-alias-label-primary)}
      .aim-kg-file,.aim-kg-heading {white-space:nowrap; overflow:hidden; text-overflow:ellipsis}
      .aim-kg-heading {flex:1 0 24px}
      .aim-kg-header button {
        display:inline-flex; align-items:center; gap:5px; border:0; background:none; color:inherit;
        border-radius:var(--dsw-radius-sm,6px); padding:4px 7px; cursor:pointer; font:inherit; white-space:nowrap;
      }
      .aim-kg-header button[data-aim-locate] {
        color:var(--dsw-alias-link); font-weight:500; background:color-mix(in srgb,currentColor 8%,transparent);
      }
      .aim-kg-header button:enabled:hover {background:var(--dsw-alias-bg-layer-2)}
      .aim-kg-header button:disabled {opacity:.65; cursor:wait}
      .aim-kg-formulas {display:flex; flex:1 0 100%; min-width:0; align-items:center; flex-wrap:wrap; gap:6px}
      .aim-kg-formulas select {
        flex:1; min-width:80px; max-width:100%; padding:4px; font:inherit; color:inherit;
        background:var(--dsw-alias-bg-layer-2); border:1px solid var(--dsw-alias-border-l3); border-radius:6px;
      }
      .aim-kg-crop {flex:1 0 100%; overflow:auto; max-height:25vh; border-radius:6px}
      .aim-kg-crop img {display:block; margin:auto; max-width:none; background:white}
      .aim-kg-text {
        flex:1; min-height:0; overflow:auto; overscroll-behavior:contain; overflow-anchor:none;
        padding:16px 22px; overflow-wrap:anywhere;
      }
      .aim-kg-match {
        margin:16px -10px; padding:9px 10px; border-radius:3px 8px 8px 3px;
        box-shadow:inset 3px 0 var(--dsw-alias-link);
        background:color-mix(in srgb,var(--dsw-alias-link) 7%,transparent);
      }
      .aim-kg-match > div > :first-child,.aim-kg-text > :first-child > div > :first-child {margin-top:0}
      .aim-kg-match > div > :last-child {margin-bottom:0}
    `

    function FormulaCrop({ sessionId, citationRef, index, t }) {
      const [attempt, setAttempt] = React.useState(0)
      const [preview, setPreview] = React.useState(null)
      React.useEffect(() => {
        const controller = new AbortController()
        const { signal } = controller
        let imageUrl
        async function load() {
          const url = new URL('api/aim-kg/citation', document.baseURI)
          url.search = new URLSearchParams({ sessionId, ref: citationRef, view: 'formula', index: String(index) }).toString()
          const response = await fetch(url, { signal, redirect: 'error', cache: 'no-store' })
          if (!response.ok) {
            const result = await response.json().catch(() => null)
            const message = typeof result?.message === 'string' ? result.message.trim() : ''
            if (!signal.aborted) setPreview({ error: message })
            return
          }
          const image = await response.blob()
          if (signal.aborted) return
          imageUrl = URL.createObjectURL(image)
          setPreview({ src: imageUrl })
        }
        load().catch(() => {
          if (!signal.aborted) setPreview({ error: '' })
        })
        return () => {
          controller.abort()
          if (imageUrl) URL.revokeObjectURL(imageUrl)
        }
      }, [sessionId, citationRef, index, attempt])
      if (preview && !preview.src) return h('div', { role: 'alert', className: 'aim-kg-crop' },
        preview.error || t('formulaFailed'), h('button', { type: 'button', onClick: () => {
          setPreview(null)
          setAttempt(attempt + 1)
        } }, t('retry')))
      return h('div', { className: 'aim-kg-crop' },
        !preview && h('span', { role: 'status' }, t('formulaLoading')),
        preview && h('img', {
          src: preview.src, alt: t('formulaAlt', { index }), onError: () => setPreview({ error: '' }),
        }),
      )
    }

    function FormulaImages({ sessionId, citation, t }) {
      const [index, setIndex] = React.useState(1)
      const [open, setOpen] = React.useState(false)
      const labels = citation.formulaLabels
      return h('div', { className: 'aim-kg-formulas' },
        h('button', { type: 'button', 'aria-expanded': open, onClick: () => setOpen(!open) }, t(open ? 'hideFormula' : 'formula')),
        labels.length > 1 && h('select', {
          'aria-label': t('selectFormula'), value: index, onChange: e => setIndex(Number(e.target.value)),
        }, labels.map((label, i) => h('option', { key: i, value: i + 1 }, (i + 1) + ' · ' + label))),
        open && h(FormulaCrop, { key: index, sessionId, citationRef: citation.ref, index, t }),
      )
    }

    function CitationHeader({ citation, tab, sessionId, locate, t }) {
      const { IconQuoteOutlineRegular, IconCodeOutlineRegular, FileTypeIcon, PermissionIconReadOnlyRegular } =
        require('@deepseek-ai/dsh-client-ui-primitives/client')
      const [error, setError] = React.useState('')
      const [pending, setPending] = React.useState('')
      const request = React.useRef()
      React.useEffect(() => () => request.current?.abort(), [])
      const { location, filename, ref, hasOriginalMarkdown, hasPdf } = citation
      const { startLine, endLine, heading, match } = location
      const range = endLine > startLine ? startLine + '–' + endLine : String(startLine)
      const position = match === 'heading' ? t('section') : t(endLine > startLine ? 'lines' : 'line', { range })
      const action = (view, icon) => h('button', {
        type: 'button', disabled: !!pending, 'aria-busy': pending === view,
        onClick: async () => {
          const controller = new AbortController()
          request.current = controller
          setPending(view)
          setError('')
          try {
            await openCitation(tab, sessionId, ref, view, controller.signal, t)
          } catch (reason) {
            if (!controller.signal.aborted) setError(reason.message || t('failed'))
          } finally {
            if (!controller.signal.aborted) setPending('')
          }
        },
      }, icon, pending === view ? t('loading') : t(view))
      return h('header', { className: 'aim-kg-header' },
        h('div', { className: 'aim-kg-title' },
          h('div', { className: 'aim-kg-file', title: filename }, filename),
          h(PermissionIconReadOnlyRegular, { size: 14 }), t('readOnly')),
        startLine ? h('button', {
          type: 'button', 'data-aim-locate': '', title: t('locate'),
          onClick: locate,
        }, h(IconQuoteOutlineRegular, { size: 14 }), position)
          : h('span', null, t('document')),
        h('span', { className: 'aim-kg-heading', title: heading }, heading),
        action('source', h(IconCodeOutlineRegular, { size: 15 })),
        hasOriginalMarkdown && action('original', h(FileTypeIcon, { kind: 'markdown', size: 15 })),
        hasPdf && action('pdf', h(FileTypeIcon, { kind: 'pdf', size: 15 })),
        citation.formulaLabels?.length > 0 && h(FormulaImages, { key: sessionId + ':' + citation.ref, sessionId, citation, t }),
        error && h('div', { role: 'alert' }, error),
      )
    }

    function CitationMarkdown({ sessionId, content, resourceAddress, useTabInfo, scrollportRef, t }) {
      const { MarkdownText } = require('@deepseek-ai/dsh-client-ui-primitives/client')
      const { tab } = useTabInfo()
      const { params, revision } = tab.navigation
      const citation = params?.aimCitation
      const text = content.kind === 'text' ? content.text : ''
      const last = content.kind === 'text' ? content.pages.at(-1) : undefined
      const waiting = last && params?.line >= last.offset + last.lines && !content.eof
      const startLine = citation?.location.startLine ?? params?.line
      const endLine = citation?.location.endLine
      const preview = React.useMemo(() => waiting ? null : AIMPreview.previewMath(text), [text, waiting])
      const sections = React.useMemo(() => {
        const split = preview ? excerpt(preview, startLine, endLine) : { before: text }
        for (const part of ['before', 'selected', 'after']) {
          if (split[part]) split[part] = safeImages(split[part] + (split.definitions ?? ''))
        }
        return split
      }, [text, preview, startLine, endLine])
      const pathImages = React.useMemo(() => citationImages(resourceAddress), [resourceAddress])
      const labels = React.useMemo(() => ({
        code: { copyLabel: t('copy'), copiedLabel: t('copied') }, footnotes: t('footnotes'),
      }), [t])
      const scroller = React.useRef(null)
      const jump = React.useRef(null)
      const cancel = React.useCallback(() => { jump.current = null }, [])
      React.useEffect(() => cancel, [revision, cancel])
      // DSH restores its saved scroll position before the first frame. An
      // undecoded image can still push the cited block down after that frame.
      // Follow only this navigation, and stop as soon as the reader moves.
      const align = React.useCallback(first => {
        const node = scroller.current
        if (first) jump.current = {}
        const pending = jump.current
        if (!node || !pending) return
        requestAnimationFrame(() => {
          if (pending !== jump.current || !node.isConnected) return
          if (pending.top !== undefined && Math.abs(node.scrollTop - pending.top) > 1) return cancel()
          reveal(node, first)
          pending.top = node.scrollTop
          if (![...node.querySelectorAll('img')].some(image => !image.complete)) cancel()
        })
      }, [cancel])
      const locate = React.useCallback(() => align(true), [align])
      const imageSettled = event => { if (event.target.tagName === 'IMG') align(false) }
      const attach = React.useCallback(node => {
        scroller.current = node
        if (!node) return scrollportRef(null)
        scrollportRef(node, {
          restoreScroll: top => { node.scrollTop = top },
          revealLine: locate,
        })
      }, [scrollportRef, locate])
      const body = (value, marked) => value && h('div', marked
        ? { className: 'aim-kg-match', 'data-aim-match': sections.row } : null,
      h(MarkdownText, { text: value, labels, pathImages, streaming: waiting }))
      return h('section', { className: 'aim-kg-document' },
        h('style', null, styles),
        citation && h(CitationHeader, { key: revision, tab, sessionId, citation, locate, t }),
        h('article', {
          className: 'aim-kg-text', ref: attach, onLoadCapture: imageSettled, onErrorCapture: imageSettled,
          onWheel: cancel, onPointerDown: cancel, onTouchStart: cancel, onKeyDown: cancel,
        },
          body(sections.before), body(sections.selected, true), body(sections.after),
        ),
      )
    }

    function registerPreview(ctx) {
      ctx.effect(() => ctx.locale.register(NS, messages))
      const t = ctx.locale.bind(NS)
      const title = () => t('title')
      ctx.effect(() => ctx.sidebarRightTabs.register({
        id: CITATION, kind: 'aim-citation', patterns: ['*.aimref'], priority: 'extension',
        canOpen: address => !!citationOf(address), title,
      }))
      ctx.effect(() => ctx.documentPreviews.register({
        id: MARKDOWN, extensions: ['aim.md'], priority: 'extension',
        loading: 'text-pages', sourceLines: true, title,
      }))
      for (const [name, key, component] of [
        ['sidebar.right.pane.tab', CITATION, CitationTab],
        ['sidebar.right.tab.document', MARKDOWN, CitationMarkdown],
      ]) {
        ctx.effect(() => ctx.slots.inject(name, () => ctx.slots.register({ name, key, locale: NS }, component)))
      }
    }

    return {
      inject: ['slots'],
      apply(ctx) {
        ctx.inject?.(['locale', 'configForms'], scope => {
          registerConnectionSettings(scope, React, require('@deepseek-ai/dsh-client-ui-primitives/client'))
        })
        ctx.inject?.(['locale', 'sidebarRightTabs', 'documentPreviews'], registerPreview)
        ctx.slots.inject('tool.call.toolview', () => ctx.slots.register({
          name: 'tool.call.toolview', key: 'kg_read_image', id: 'dsh-kg-image',
        }, ImageToolView))
      },
    }
  },
})
