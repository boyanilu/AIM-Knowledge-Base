import { spawn, spawnSync } from 'node:child_process'
import { mkdir, mkdtemp, readFile, realpath, rm, symlink, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { boot, getDshRuntimeVersion, readProfilePatches, type ProfileContext } from '@deepseek-ai/dsh-app-boot'
import * as Connection from '@deepseek-ai/dsh-client-connection'
import ConfigEditor from '@deepseek-ai/dsh-config-editor'
import { LocalCredentialProvider } from '@deepseek-ai/dsh-credentials-local'
import SettingsForms from '@deepseek-ai/dsh-settings'
import { ToolCallId } from '@deepseek-ai/dsh-llm'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { parse } from 'yaml'
import * as DshKg from '../src/index.ts'
import { withCliProfileLock } from '../src/cli/profile-lock.ts'
import { resolveCliHostInstallation } from '../src/cli/host-profile.ts'
import { createCliRuntime } from '../src/cli/runtime.ts'
import { registerKgSettings, KG_CREDENTIAL_KEY, KgConnectionStore } from '../src/connection/store.ts'
import { toolHost } from './tool-host.ts'

const directories: string[] = []
const descriptor = {
  schemaVersion: 1 as const, name: 'Selected profile KG',
  apiUrl: 'http://127.0.0.1:54321/api/v1', mcpUrl: 'http://127.0.0.1:54321/mcp/',
  accessToken: 'profile-secret-token', defaultSourceId: 'saved-source',
}

async function profile(name = 'chosen') {
  // Use the fixture's host even when the developer has selected a real CLI for check:pack.
  vi.stubEnv('DSH_BIN', undefined)
  const home = await mkdtemp(join(tmpdir(), 'dsh-kg-selected-'))
  directories.push(home)
  const dir = join(home, 'profiles', name)
  const bundle = join(dir, 'node_modules', 'fixture-bundle')
  await mkdir(bundle, { recursive: true })
  const hostPackage = join(dir, 'node_modules', '@deepseek-ai', 'dsh')
  await mkdir(hostPackage, { recursive: true })
  const version = getDshRuntimeVersion()
  await writeFile(join(hostPackage, 'package.json'), JSON.stringify({ name: '@deepseek-ai/dsh', version }))
  await writeFile(join(dir, 'package.json'), JSON.stringify({ dsh: { profile: { bundles: ['fixture-bundle'] } } }))
  await writeFile(join(bundle, 'package.json'), JSON.stringify({ name: 'fixture-bundle', version: '1.0.0', peerDependencies: { '@deepseek-ai/dsh-settings': version }, dsh: { bundle: { patch: 'cordis.patch.yml' } } }))
  await writeFile(join(bundle, 'cordis.patch.yml'), `- insert:
    - id: config-editor
      name: cordis:config-editor
    - id: settings
      name: cordis:settings
    - id: dsh-kg
      name: cordis:dsh-kg
      config:
        requestTimeoutMs: 23456
        discoveryUrls: [http://127.0.0.1:1]
`)
  await writeFile(join(dir, 'cordis.patch.yml'), '# keep this comment\n- id: dsh-kg\n  config:\n    requestTimeoutMs: 23456\n    discoveryUrls: [http://127.0.0.1:1]\n    maxReadChars: 12345\n- id: settings\n  disabled: false\n')
  await writeFile(join(dir, 'cordis.yml'), '[]\n')
  return { home, dir }
}

async function host(home: string, dir: string) {
  const profileContext = {
    name: 'chosen', home, dir, patchPath: join(dir, 'cordis.patch.yml'),
    cwd: dir, installAnchor: join(dir, 'package.json'), startedBundles: ['fixture-bundle'],
    overlayPaths: [], telemetryDisabledEnv: undefined,
  } satisfies ProfileContext
  const ctx = await boot('dsh-kg-test', join(dir, 'cordis.yml'), await readProfilePatches('dsh', profileContext), async child => {
    child.provide('profileContext', profileContext)
    await child.plugin(toolHost)
    await child.plugin(LocalCredentialProvider, { dshHome: home, watch: false })
    child.loader.builtins['config-editor'] = ConfigEditor
    child.loader.builtins.settings = SettingsForms
    child.loader.builtins['dsh-kg'] = DshKg
    child.provide('fs', { resolve: () => Promise.reject(new Error('no discovery file')), readText: () => Promise.reject(new Error('no discovery file')) } as never)
    child.provide('attachments', {
      imageLimits: { maxImageBytes: 1024, maxMessageImageBytes: 2048 },
      saveImage: async () => { throw new Error('image storage is unused in this fixture') },
    } as never)
  })
  return { ctx, dispose: () => ctx.fiber.dispose() }
}

afterEach(async () => {
  vi.unstubAllEnvs()
  for (const directory of directories.splice(0)) await rm(directory, { recursive: true, force: true })
})

describe('selected-profile connection persistence', () => {
  it('switches the live tools through the owner-only settings route and reopens the same grant in the CLI', async () => {
    const { withFakeKgServer } = await import('../../../examples/local/fake-kg-server.mjs')
    const { home, dir } = await profile()
    const hosted = await host(home, dir)
    const { ctx } = hosted
    try {
      const transport = await ctx.plugin(Connection)
      const handler = ctx.connection.createSharedFetchHandler('/api')
      const url = 'http://localhost/api/aim-kg/connection'
      const request = (body?: object) => new Request(url, body && {
        method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body),
      })
      const owner = ctx.connection.browserPeer
      const call = (body?: object) => handler.fetch(request(body), owner)
      const list = async () => {
        const batch = await ctx.tools.execute({
          calls: [{ type: 'tool-call', id: ToolCallId('list'), name: 'kg_list_sources', arguments: '{}' }],
          signal: new AbortController().signal,
        })
        expect(batch.results[0]!.result.isError).toBe(false)
      }
      const guest = ctx.connection.createPeer({ principal: { kind: 'guest' } as never })
      expect((await handler.fetch(request({ action: 'save' }), guest)).status).toBe(403)
      await withFakeKgServer(async (first: { origin: string; requests: string[] }) => {
        const patch = join(dir, 'cordis.patch.yml')
        const before = await readFile(patch, 'utf8')
        const tested = await call({ action: 'test', url: first.origin })
        expect(await tested.json()).toEqual({ url: first.origin, sourceCount: 1, saved: false })
        expect(await readFile(patch, 'utf8')).toBe(before)
        expect((await call({ action: 'save', url: first.origin })).ok).toBe(true)
        await list()
        const previous = first.requests.length
        await withFakeKgServer(async (second: { origin: string; requests: string[] }) => {
          const exported = await (await fetch(second.origin + '/api/v1/system/dsh-connection')).json()
          const saved = await call({ action: 'save', url: second.origin, descriptor: exported })
          expect(await saved.json()).toEqual({ url: second.origin, sourceCount: 1, saved: true })
          const queries = () => second.requests.filter(route => route === 'GET /api/v1/sources').length
          const count = queries()
          await list()
          expect(queries()).toBeGreaterThan(count)
          expect(first.requests).toHaveLength(previous)
          expect(await (await call()).json()).toEqual({ url: second.origin, source: 'saved' })
          const contents = await readFile(patch, 'utf8')
          expect(contents).not.toContain(exported.accessToken)
          expect(parse(contents)[0].config).toMatchObject({ maxReadChars: 12345, connection: {
            apiUrl: exported.apiUrl, mcpUrl: exported.mcpUrl, credentialId: 'profile',
          } })
          await expect(ctx.credentials.readRecord(KG_CREDENTIAL_KEY)).resolves.toBeUndefined()
          const cli = await createCliRuntime({ dshHome: home, profileDir: dir })
          try { await expect(cli.store.load()).resolves.toEqual(exported) } finally { await cli.dispose() }
        })
      })
      await transport.dispose()
      expect((await call()).status).toBe(404)
    } finally { await hosted.dispose() }
  })

  it('reads CLI setup from real SettingsForms after restart and preserves ordinary config', async () => {
    const { home, dir } = await profile()
    const cli = await createCliRuntime({ dshHome: home, profileDir: dir })
    try { await cli.store.save(descriptor) } finally { await cli.dispose() }
    const patch = await readFile(join(dir, 'cordis.patch.yml'), 'utf8')
    expect(patch).toContain('# keep this comment')
    expect(patch).not.toContain(descriptor.accessToken)
    expect(parse(patch)[0].config).toMatchObject({ maxReadChars: 12345, connection: { defaultSourceId: 'saved-source', apiUrl: descriptor.apiUrl } })
    const hosted = await host(home, dir)
    try {
      const row = [...hosted.ctx.loader.entries()].find(entry => entry.options.id === 'dsh-kg')!
      expect(row).toBeDefined()
      expect(row.fiber?.state).toBe(2)
      expect(hosted.ctx.settings.describe().find(form => form.ns === 'dsh-kg')?.value).toMatchObject({ connection: { defaultSourceId: 'saved-source' } })
      const store = new KgConnectionStore({ credentials: hosted.ctx.credentials, settings: registerKgSettings(hosted.ctx, row.fiber!.config.connection) })
      await expect(store.load()).resolves.toEqual(descriptor)
      await store.save({ ...descriptor, name: 'Host edit', defaultSourceId: 'host-source' })
      expect(row.fiber?.config.requestTimeoutMs).toBe(23456)
      expect(row.fiber?.config.maxReadChars).toBe(12345)
    } finally { await hosted.dispose() }
    const restarted = await createCliRuntime({ dshHome: home, profileDir: dir })
    try { await expect(restarted.store.load()).resolves.toEqual({ ...descriptor, name: 'Host edit', defaultSourceId: 'host-source' }) } finally { await restarted.dispose() }
    expect(await readFile(join(home, '.credentials.yaml'), 'utf8')).toContain('dsh-kg/local')
  })

  it('uses the installed host version in the standalone bundle despite the independent plugin version', async () => {
    const { home, dir } = await profile()
    const cli = await createCliRuntime({ dshHome: home, profileDir: dir })
    try { await cli.store.save(descriptor) } finally { await cli.dispose() }
    const bundleRoot = join(home, 'standalone-plugin')
    await mkdir(join(bundleRoot, 'lib'), { recursive: true })
    await writeFile(join(bundleRoot, 'package.json'), JSON.stringify({ type: 'module', version: '1.2.3' }))
    const { build } = await import('esbuild')
    const output = join(bundleRoot, 'lib', 'dsh-kg-cli.js')
    await build({
      entryPoints: [fileURLToPath(new URL('../src/cli.ts', import.meta.url))], outfile: output,
      bundle: true, platform: 'node', format: 'esm', target: 'node24',
      banner: { js: "import { createRequire as dshKgCreateRequire } from 'node:module'; const require = dshKgCreateRequire(import.meta.url);" },
    })
    const connectionFile = join(home, 'connection.json')
    await writeFile(connectionFile, JSON.stringify(descriptor))
    const result = spawnSync(process.execPath, [output, 'doctor'], {
      cwd: dir, encoding: 'utf8', env: { ...process.env, DSH_HOME: home, KG_DSH_CONNECTION_FILE: connectionFile },
    })
    expect(result.status, result.stderr + result.stdout).toBe(1)
    expect(`${result.stdout}\n${result.stderr}`).toMatch(/KG 未就绪|KG 检查失败/)
    expect(result.stderr).not.toMatch(/profile containing dsh-kg|Cannot find|package version/)
  })

  it('uses the bundled desktop host even when the profile has a different DSH version', async () => {
    const { home, dir } = await profile()
    const resourcesPath = join(home, 'resources')
    const installed = join(resourcesPath, 'app.asar', 'dsh', 'node_modules', '@deepseek-ai', 'dsh')
    await mkdir(installed, { recursive: true })
    const anchor = join(installed, 'package.json')
    const version = '0.4.0-rc.1'
    await writeFile(anchor, JSON.stringify({ name: '@deepseek-ai/dsh', version }))
    vi.stubGlobal('process', Object.create(process, { resourcesPath: { value: resourcesPath } }))
    try {
      expect(resolveCliHostInstallation(dir, { DSH_DESKTOP_NODE_EXECUTABLE: process.execPath }))
        .toEqual({ anchor: await realpath(anchor), version })
      expect(resolveCliHostInstallation(dir, {}).version).toBe(getDshRuntimeVersion())
    } finally { vi.unstubAllGlobals() }
  })

  it('resolves the actual PATH symlink when the selected profile carries no host modules', async () => {
    const { home, dir } = await profile()
    await rm(join(dir, 'node_modules', '@deepseek-ai', 'dsh'), { recursive: true })
    const installed = join(home, 'installed-host', 'node_modules', '@deepseek-ai', 'dsh')
    const bin = join(home, 'installed-host', 'bin')
    await mkdir(join(installed, 'lib'), { recursive: true })
    await mkdir(bin)
    await writeFile(join(installed, 'package.json'), JSON.stringify({ name: '@deepseek-ai/dsh', version: '0.2.0-rc.2' }))
    await writeFile(join(installed, 'lib', 'bin.js'), '')
    if (process.platform === 'win32') {
      // Windows package managers install a command shim beside the node_modules directory.
      await writeFile(join(bin, 'dsh.cmd'), '@node "%~dp0../node_modules/@deepseek-ai/dsh/lib/bin.js" %*')
    } else {
      await symlink(join(installed, 'lib', 'bin.js'), join(bin, 'dsh'))
    }
    expect(resolveCliHostInstallation(dir, { PATH: bin })).toEqual({
      anchor: await realpath(join(installed, 'package.json')), version: '0.2.0-rc.2',
    })
    await writeFile(join(installed, 'package.json'), JSON.stringify({ name: '@deepseek-ai/dsh' }))
    expect(() => resolveCliHostInstallation(dir, { PATH: bin })).toThrow(/cannot resolve the installed dsh package/)
  })

  it('refuses bundle peers that reject the installed host before touching profile or credential', async () => {
    const { home, dir } = await profile()
    const original = await readFile(join(dir, 'cordis.patch.yml'), 'utf8')
    await writeFile(join(dir, 'node_modules', '@deepseek-ai', 'dsh', 'package.json'), JSON.stringify({ name: '@deepseek-ai/dsh', version: '0.2.2-rc.5' }))
    const cli = await createCliRuntime({ dshHome: home, profileDir: dir })
    try {
      await expect(cli.store.save(descriptor)).rejects.toThrow(/incompatible with dsh 0\.2\.2-rc\.5/)
      expect(await readFile(join(dir, 'cordis.patch.yml'), 'utf8')).toBe(original)
      // Selecting a profile grant requires resolving the profile before reading any record.
      await expect(cli.store.load()).rejects.toThrow(/incompatible with dsh 0\.2\.2-rc\.5/)
      await expect(readFile(join(home, '.credentials.yaml'))).rejects.toMatchObject({ code: 'ENOENT' })
    } finally { await cli.dispose() }
  })

  it('preserves the manager lock when running as its recorded child', async () => {
    const { dir } = await profile()
    const lock = `${process.ppid}\n`
    const record = JSON.stringify({ pid: process.pid, grouped: false })
    await writeFile(join(dir, 'package.json.lock'), lock)
    await mkdir(join(dir, '.plugin-manager'))
    await writeFile(join(dir, '.plugin-manager', 'run.json'), record)

    const operation = vi.fn(async () => 'saved')
    await expect(withCliProfileLock(dir, operation, { waitMs: 25 })).resolves.toBe('saved')
    expect(operation).toHaveBeenCalledOnce()
    expect(await readFile(join(dir, 'package.json.lock'), 'utf8')).toBe(lock)
    expect(await readFile(join(dir, '.plugin-manager', 'run.json'), 'utf8')).toBe(record)
  }, 15_000)

  it('does not borrow or delete an unrelated live writer lock with a forged run record', async () => {
    const { dir } = await profile()
    const writer = spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)'], { stdio: 'ignore' })
    if (writer.pid === undefined) throw new Error('writer fixture did not start')
    try {
      const lock = `${writer.pid}\n`
      await writeFile(join(dir, 'package.json.lock'), lock)
      await mkdir(join(dir, '.plugin-manager'))
      await writeFile(join(dir, '.plugin-manager', 'run.json'), JSON.stringify({ pid: process.ppid, grouped: false }))
      let wrote = false
      await expect(withCliProfileLock(dir, async () => { wrote = true }, { waitMs: 25 })).rejects.toThrow(/writer lock/)
      expect(wrote).toBe(false)
      expect(await readFile(join(dir, 'package.json.lock'), 'utf8')).toBe(lock)
      await rm(join(dir, 'package.json.lock'))
      await expect(withCliProfileLock(dir, async () => { wrote = true }, { waitMs: 25 })).resolves.toBeUndefined()
      expect(wrote).toBe(true)
    } finally {
      const stopped = new Promise<void>(resolve => writer.once('close', () => resolve()))
      writer.kill('SIGTERM')
      await stopped
    }
  }, 15_000)

  it('preserves inherited config when creating a new connection override', async () => {
    const { home, dir } = await profile()
    await writeFile(join(dir, 'cordis.patch.yml'), '# only unrelated profile policy\n- id: settings\n  disabled: false\n')
    const cli = await createCliRuntime({ dshHome: home, profileDir: dir })
    try { await cli.store.save(descriptor) } finally { await cli.dispose() }
    const rows = parse(await readFile(join(dir, 'cordis.patch.yml'), 'utf8'))
    expect(rows.find((row: { id: string }) => row.id === 'dsh-kg').config).toMatchObject({
      requestTimeoutMs: 23456, discoveryUrls: ['http://127.0.0.1:1'],
      connection: { defaultSourceId: 'saved-source' },
    })
    const hosted = await host(home, dir)
    try { expect(hosted.ctx.settings.describe().find(form => form.ns === 'dsh-kg')).toBeDefined() } finally { await hosted.dispose() }
  })

  it('refuses a home override before changing the profile or shared credential', async () => {
    const { home, dir } = await profile()
    const original = await readFile(join(dir, 'cordis.patch.yml'), 'utf8')
    await writeFile(join(home, 'cordis.patch.yml'), '- id: dsh-kg\n  config:\n    connection:\n      name: Home connection\n')
    const cli = await createCliRuntime({ dshHome: home, profileDir: dir })
    try {
      await expect(cli.store.save(descriptor)).rejects.toThrow(/home patch/)
      expect(await readFile(join(dir, 'cordis.patch.yml'), 'utf8')).toBe(original)
      await expect(cli.store.load()).resolves.toBeUndefined()
    } finally { await cli.dispose() }
  })

  it('does not overwrite embedded config or credential when setup targets an embedded profile', async () => {
    const { home, dir } = await profile()
    const original = '- id: dsh-kg\n  config:\n    mode: embedded\n    pythonCommand: python3\n    envFile: /existing.env\n    namespaces: [{id: docs, label: Docs}]\n'
    await writeFile(join(dir, 'cordis.patch.yml'), original)
    const cli = await createCliRuntime({ dshHome: home, profileDir: dir })
    try {
      await expect(cli.store.save(descriptor)).rejects.toThrow(/embedded/)
      expect(await readFile(join(dir, 'cordis.patch.yml'), 'utf8')).toBe(original)
      await expect(cli.store.load()).resolves.toBeUndefined()
    } finally { await cli.dispose() }
  })

  it('isolates endpoints in different profiles while retaining the existing shared credential key', async () => {
    const { home, dir } = await profile()
    const another = join(home, 'profiles', 'another')
    await mkdir(another)
    await writeFile(join(another, 'package.json'), JSON.stringify({ dsh: { profile: { bundles: [] } } }))
    await writeFile(join(another, 'cordis.patch.yml'), '[]\n')
    const selected = await createCliRuntime({ dshHome: home, profileDir: dir })
    try { await selected.store.save(descriptor) } finally { await selected.dispose() }
    expect(await readFile(join(another, 'cordis.patch.yml'), 'utf8')).toBe('[]\n')
    const hosted = await host(home, dir)
    try {
      await expect(hosted.ctx.credentials.readRecord(KG_CREDENTIAL_KEY)).resolves.toMatchObject({ payload: { accessToken: descriptor.accessToken } })
      const batch = await hosted.ctx.tools.execute({
        calls: [{ type: 'tool-call', id: ToolCallId('saved-only'), name: 'kg_status', arguments: '{}' }],
        signal: new AbortController().signal,
      })
      expect(batch.results[0]!.result.isError).toBe(true)
    } finally { await hosted.dispose() }
  })
})
