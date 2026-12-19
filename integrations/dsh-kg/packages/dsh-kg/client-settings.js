import { backendUrl, changesRemotePort, descriptorBackend, isLoopback } from './src/connection/backend.ts'
import { parseConnectionDescriptor } from './src/connection/descriptor.ts'

const NS = 'aimKgConnection'
const messages = {
  zh: {
    title: '知识库连接', address: '后端地址', port: '端口', discover: '自动发现', import: '导入配置',
    test: '测试连接', save: '保存', load: '正在读取连接…', discovering: '正在查找本机知识库…',
    testing: '正在测试连接…', saving: '正在验证并保存…', reading: '正在读取配置…',
    hint: '本机可自动发现。首次连接远程服务，请从 AIM 的「设置 → 集成 → Agent 插件」下载配置后导入。',
    current: '已保存 {url}', automatic: '自动连接 {url}', none: '尚未发现知识库，请填写地址或导入配置。',
    discovered: '已发现知识库，保存后使用此地址。', imported: '已读取配置，请核对地址后保存。',
    tested: '测试通过 · {count} 个知识库', saved: '已保存并连接 · {count} 个知识库',
    edited: '保存时会自动测试连接。', readOnly: '当前配置为只读。',
    confirmPort: '我确认新端口仍指向同一后端，允许使用已保存的凭据。', insecure: '远程 HTTP 会明文传输凭据，建议使用 HTTPS。',
    invalidUrl: '请输入有效的 HTTP(S) 地址，不含账号、密码、查询参数或片段。', invalidPort: '端口应为 1 到 65535 之间的整数，或留空使用默认端口。',
    invalidFile: '请使用 AIM 导出的有效连接配置文件。',
    invalidConfig: '无法读取原连接，请重新发现或导入配置。', needsFile: '此地址没有可用凭据，请导入目标后端的连接文件。',
    wrongServer: '连接配置与填写的地址不一致，请重新发现或导入。', notFound: '未发现知识库，请检查后端是否启动、地址和端口是否正确。',
    unauthorized: '认证失败，请重新发现或导入最新配置。', incompatible: '当前后端版本不支持此插件，请检查 AIM 版本。',
    unreachable: '连接失败，请检查后端是否启动、地址和端口是否正确。', timeout: '连接超时，请检查后端后重试。',
    saveFailed: '保存失败，请检查 DSH 的配置和凭据写入权限。', busy: '正在保存其他修改，请稍后重试。',
    failed: '无法访问插件设置，请检查 DSH 连接后重试。',
  },
  en: {
    title: 'Knowledge base connection', address: 'Backend address', port: 'Port', discover: 'Auto-detect', import: 'Import file',
    test: 'Test connection', save: 'Save', load: 'Loading connection…', discovering: 'Looking for a local server…',
    testing: 'Testing connection…', saving: 'Checking and saving…', reading: 'Reading file…',
    hint: 'Local servers can be detected automatically. For a new remote server, import agent-connection.json from AIM Settings → Integrations → Agent plugin.',
    current: 'Saved server · {url}', automatic: 'Auto-detected · {url}', none: 'No server detected. Enter an address or import a connection file.',
    discovered: 'Server detected. Save to use this address.', imported: 'File loaded. Check the address before saving.',
    tested: 'Connection successful · {count} knowledge bases', saved: 'Saved and connected · {count} knowledge bases',
    edited: 'Saving checks both REST and MCP.', readOnly: 'This profile is read-only.',
    confirmPort: 'I confirm the new port serves the same backend and can receive the saved credential.', insecure: 'Remote HTTP sends credentials in plain text. Use HTTPS when possible.',
    invalidUrl: 'Enter an HTTP(S) address without credentials, a query or a fragment.', invalidPort: 'Use a port from 1 to 65535 or leave it blank for the default.',
    invalidFile: 'Import a connection JSON file from AIM with REST and MCP on the same server.',
    invalidConfig: 'Could not load the connection. Detect the server or import a file.', needsFile: 'Import the connection file from this server to authorize it.',
    wrongServer: 'The server address does not match. Detect the server or import its file again.', notFound: 'No knowledge base found. Check the address and port and make sure the server is running.',
    unauthorized: 'Authorization failed. Detect the server or import an updated file.', incompatible: 'The server lacks required KG or MCP capabilities.',
    unreachable: 'Connection failed. Check the address, port, REST and MCP services.', timeout: 'Connection timed out. Check the server and retry.',
    saveFailed: 'Could not save. Check write access to DSH settings and credentials.', busy: 'Another save is in progress. Try again shortly.',
    failed: 'Could not access plugin settings. Check the DSH connection and try again.',
  },
}

function fields(value) {
  const url = new URL(backendUrl(value))
  const port = url.port
  url.port = ''
  return { address: url.href.replace(/\/$/, ''), port }
}

function target({ address, port }) {
  try {
    const base = backendUrl(address)
    // URL.port elides an explicitly entered 80 or 443.
    if (/^https?:\/\/[^/]+:\d+(?:\/|$)/iu.test(address.trim())) return { url: base, inlinePort: true }
    if (port && (!/^\d{1,5}$/.test(port) || Number(port) < 1 || Number(port) > 65535)) return { error: 'invalidPort' }
    const url = new URL(base)
    url.port = port
    return { url: backendUrl(url.href) }
  } catch { return { error: 'invalidUrl' } }
}

async function request(input, signal) {
  const response = await fetch(new URL('api/aim-kg/connection', document.baseURI), {
    signal, cache: 'no-store', redirect: 'error',
    ...(input && { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(input) }),
  })
  if (response.status === 404 && !input) return { unavailable: true }
  const data = await response.json()
  if (!response.ok) return { error: Object.hasOwn(messages.en, data.error) ? data.error : 'failed' }
  return data
}

export function registerConnectionSettings(ctx, React, { Button, Input }) {
  const h = React.createElement
  const form = ctx.configForms.get('dsh-kg')
  const subscribe = listener => form.subscribe(listener)
  const writable = () => form.getSnapshot().writable

  function ConnectionSettings({ t }) {
    const canSave = React.useSyncExternalStore(subscribe, writable)
    const [current, setCurrent] = React.useState({})
    const [draft, setDraft] = React.useState(() => fields('http://127.0.0.1:8000'))
    const [confirmed, setConfirmed] = React.useState(false)
    const [pending, setPending] = React.useState('load')
    const [notice, setNotice] = React.useState({})
    const file = React.useRef(null)
    const imported = React.useRef()
    const active = React.useRef()
    const { url, error, inlinePort } = target(draft)
    const confirm = current.source === 'saved' && !draft.discovered && !imported.current && url && changesRemotePort(current.url, url)
    const disabled = !!pending || !url || (confirm && !confirmed)

    function edit(next, status = 'edited', descriptor) {
      imported.current = descriptor
      setDraft(next)
      setConfirmed(false)
      setNotice({ status })
    }

    async function run(action, selected) {
      active.current?.abort()
      const controller = new AbortController()
      active.current = controller
      const { signal } = controller
      setPending(action)
      setNotice({})
      try {
        if (action === 'reading') {
          imported.current = undefined
          if (selected.size > 16_384) throw new Error()
          const descriptor = parseConnectionDescriptor(JSON.parse(await selected.text()))
          if (!signal.aborted) edit(fields(descriptorBackend(descriptor)), 'imported', descriptor)
          return
        }
        const result = await request(action === 'load' ? undefined : action === 'discovering' ? { action: 'discover' } : {
          action: action === 'saving' ? 'save' : 'test', url, descriptor: imported.current,
          source: draft.discovered ? 'discovered' : current.source === 'saved' && current.url === url ? 'saved' : undefined,
          confirmFrom: confirm && confirmed ? current.url : undefined,
        }, signal)
        if (signal.aborted) return
        if (result.error) return setNotice({ error: result.error })
        if (action === 'load' || action === 'discovering') {
          if (action === 'load') setCurrent(result)
          if (result.url) edit({ ...fields(result.url), discovered: result.source === 'discovered' }, action === 'load' ? undefined : 'discovered')
          if (action === 'load') setNotice(result.url ? {} : { status: 'none' })
        } else {
          if (result.saved) {
            setCurrent({ url: result.url, source: 'saved' })
            edit(fields(result.url))
          }
          setNotice({ status: result.saved ? 'saved' : 'tested', count: result.sourceCount })
        }
      } catch {
        if (!signal.aborted) setNotice({ error: action === 'reading' ? 'invalidFile' : 'failed' })
      } finally {
        if (!signal.aborted) setPending('')
      }
    }

    React.useEffect(() => {
      run('load')
      return () => { active.current?.abort(); imported.current = undefined }
    }, [])

    if (current.unavailable) return null
    const failure = notice.error || error
    const secondary = { color: 'var(--dsw-alias-label-secondary)', fontSize: 13, lineHeight: 1.55, overflowWrap: 'anywhere' }
    const row = { display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }
    const label = { display: 'grid', gridTemplateColumns: 'minmax(0, 1fr)', gap: 6, minWidth: 0, fontSize: 13 }
    const button = (name, onClick, variant, blocked = !!pending) => h(Button, {
      type: 'button', variant, onClick, disabled: blocked,
    }, t(name))
    return h('section', { 'data-aim-kg-connection': '', 'aria-busy': !!pending, style: { display: 'grid', gap: 12, minWidth: 0 } },
      h('div', { style: { ...row, justifyContent: 'space-between' } },
        h('h3', { style: { margin: 0, fontSize: 15, fontWeight: 600 } }, t('title')),
        h('div', { style: row },
          button('discover', () => run('discovering'), 'ghost'),
          button('import', () => file.current.click(), 'outline'),
          h('input', { hidden: true, ref: file, type: 'file', accept: '.json,application/json', onChange: e => {
            const selected = e.target.files[0]
            e.target.value = ''
            if (selected) run('reading', selected)
          } }))),
      current.url && h('div', { style: secondary }, t(current.source === 'saved' ? 'current' : 'automatic', { url: current.url })),
      h('div', { style: { display: 'grid', gridTemplateColumns: 'minmax(0, 1fr) minmax(72px, 20%)', gap: 12 } },
        h('label', { style: label }, t('address'), h(Input, {
          value: draft.address, disabled: !!pending, spellCheck: false, autoComplete: 'off', placeholder: 'https://kb.example.com',
          onChange: e => edit({ address: e.target.value, port: draft.port }),
          onPaste: e => {
            try {
              const next = fields(e.clipboardData.getData('text'))
              e.preventDefault()
              edit(next)
            } catch { /* Let the input show the invalid value. */ }
          },
          onBlur: () => {
            if (inlinePort) edit(fields(url))
          },
        })),
        h('label', { style: label }, t('port'), h(Input, {
          value: draft.port, disabled: !!pending, inputMode: 'numeric', placeholder: url?.startsWith('https:') ? '443' : '80',
          onChange: e => edit({ address: draft.address, port: e.target.value }),
        }))),
      h('div', { style: secondary }, t('hint')),
      url?.startsWith('http:') && !isLoopback(url) && h('div', { style: secondary }, t('insecure')),
      confirm && h('label', { style: { ...row, fontSize: 13 } },
        h('input', { type: 'checkbox', checked: confirmed, disabled: !!pending, onChange: e => setConfirmed(e.target.checked) }), t('confirmPort')),
      h('div', { style: row },
        h('div', { role: failure ? 'alert' : 'status', style: {
          ...secondary, flex: '1 1 160px', ...(failure && { color: 'var(--dsw-alias-state-error-primary)' }),
        } }, pending ? t(pending) : failure ? t(failure) : !canSave ? t('readOnly') : notice.status ? t(notice.status, { count: notice.count }) : null),
        h('div', { style: { ...row, marginLeft: 'auto' } },
          button('test', () => run('testing'), 'outline', disabled),
          button('save', () => run('saving'), 'primary', disabled || !canSave))))
  }

  ctx.effect(() => ctx.locale.register(NS, messages))
  const name = 'plugins.bundle.config'
  ctx.effect(() => ctx.configForms.whileServed(['dsh-kg'], () =>
    ctx.slots.inject(name, () => ctx.slots.register({ name, key: '@aim-lab/dsh-kg', locale: NS }, ConnectionSettings))))
}
