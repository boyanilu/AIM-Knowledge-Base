import assert from 'node:assert/strict'
import { createRequire } from 'node:module'
import { pathToFileURL } from 'node:url'
import { execFileSync, spawn, spawnSync } from 'node:child_process'
import { copyFile, mkdir, mkdtemp, readFile, readdir, realpath, rename, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { delimiter, dirname, join, resolve } from 'node:path'
import { connect } from 'node:net'
import { createInterface } from 'node:readline'
import { parseArgs } from 'node:util'

// A pnpm lifecycle provides the CLI entry point, including on Windows where pnpm is a .cmd shim.
function runPnpm(args, options) {
  const cli = process.env.npm_execpath
  if (cli && /pnpm\.[cm]?js$/iu.test(cli)) return execFileSync(process.execPath, [cli, ...args], options)
  return execFileSync('pnpm', args, options)
}

const { values: { 'with-web-integrations': withWebIntegrations, 'pack-destination': output } } = parseArgs({
  options: { 'with-web-integrations': { type: 'boolean' }, 'pack-destination': { type: 'string' } },
})
// A release must contain only the archives installed below, never leftovers from a previous build.
const destination = output ? resolve(output) : await mkdtemp(join(tmpdir(), 'dsh-kg-pack-'))
if (output) await mkdir(destination)
runPnpm(['run', 'build'], { stdio: 'inherit' })
execFileSync(process.execPath, ['--check', 'packages/dsh-kg/lib/dsh-kg-cli.js'], { stdio: 'inherit' })
execFileSync(process.execPath, ['--check', 'packages/dsh-kg/lib/client.js'], { stdio: 'inherit' })
runPnpm(['--filter', '@aimlab/dsh-kg', 'pack', '--pack-destination', destination], { stdio: 'inherit' })
const archive = (await readdir(destination)).find(file => file.endsWith('.tgz'))
if (!archive) throw new Error('package archive was not created')
// GNU tar interprets a Windows drive letter in its archive argument as a remote host.
const tarOptions = { cwd: destination, encoding: 'utf8' }
const listing = execFileSync('tar', ['-tzf', archive], tarOptions)
const entries = listing.split(/\r?\n/u).filter(Boolean)
const required = [
  'package/package.json', 'package/lib/index.js', 'package/lib/index.d.ts', 'package/lib/cli.js',
  'package/lib/dsh-kg-cli.js', 'package/cordis.patch.yml', 'package/lib/client.js',
  'package/lib/local/citations.js', 'package/lib/local/preview.js', 'package/lib/tools/search-image.js',
  'package/lib/connection/editor.js', 'package/locale/zh.json', 'package/locale/en.json',
  'package/runtime/pyproject.toml', 'package/runtime/uv.lock',
  'package/runtime/src/dsh_kg_runtime/__main__.py', 'package/scripts/setup-runtime.mjs',
  'package/docs/embedded.md', 'package/THIRD_PARTY_NOTICES',
  'package/CHANGELOG.md',
  'package/README.md', 'package/README.zh.md', 'package/LICENSE',
]
for (const path of required) {
  if (!entries.includes(path)) throw new Error(`package is missing ${path}`)
}
const forbidden = [/\.env(?:\.|$)/, /\.zleap/, /\.sqlite(?:3)?$/, /lancedb/i, /__pycache__/, /\/\.venv(?:\/|$)/, /\/tests?\//, /\.map$/, /\/src\/.*\.ts$/]
for (const entry of entries) {
  if (forbidden.some(pattern => pattern.test(entry))) throw new Error(`forbidden package entry: ${entry}`)
}

function readPackedFile(filename, options = {}) {
  return execFileSync('tar', ['-xOf', archive, `package/${filename}`], { ...tarOptions, ...options })
}

const archivePath = join(destination, archive)
const manifest = JSON.parse(readPackedFile('package.json'))
for (const language of ['zh', 'en']) {
  const { meta } = JSON.parse(readPackedFile(`locale/${language}.json`))
  assert.ok(meta.title && meta.description && entries.includes(`package/${meta.detail}`),
    `missing plugin overview or detail document for ${language}`)
}
if (manifest.bin?.['dsh-kg'] !== './lib/dsh-kg-cli.js') {
  throw new Error('package bin dsh-kg must point to the standalone CLI bundle')
}
const duplicatedPeers = Object.keys(manifest.dependencies ?? {}).filter(name => name in (manifest.peerDependencies ?? {}))
if (duplicatedPeers.length > 0) throw new Error(`package dependencies duplicate host peers: ${duplicatedPeers.join(', ')}`)
const packedCli = readPackedFile('lib/dsh-kg-cli.js', { maxBuffer: 8 * 1024 * 1024 })
const packedClient = readPackedFile('lib/client.js', { maxBuffer: 8 * 1024 * 1024 })
if (/(?:from\s+|import\()["']@deepseek-ai\//u.test(packedCli)) {
  throw new Error('standalone CLI bundle still imports a host service package')
}
if (!packedCli.includes('/*! Bundled license information:')) {
  throw new Error('standalone CLI bundle does not preserve esbuild legal comments')
}
const packedNotices = readPackedFile('THIRD_PARTY_NOTICES', { maxBuffer: 8 * 1024 * 1024 })
for (const packageName of ['@deepseek-ai/cordis', '@deepseek-ai/schemastery', '@modelcontextprotocol/sdk', 'ajv', 'mdast-util-from-markdown']) {
  if (!new RegExp(`^## ${packageName.replaceAll('/', '\\/')}@[^\\n]+$`, 'mu').test(packedNotices)) {
    throw new Error(`THIRD_PARTY_NOTICES does not cover ${packageName}`)
  }
}
if (!/^Source: .+$/mu.test(packedNotices) || !/^License: .+$/mu.test(packedNotices) || !/^License file: .+$/mu.test(packedNotices)) {
  throw new Error('THIRD_PARTY_NOTICES is missing source, license, or license-file evidence')
}

runPnpm(['run', 'build'], { stdio: 'inherit' })
if (packedCli !== await readFile('packages/dsh-kg/lib/dsh-kg-cli.js', 'utf8')) {
  throw new Error('standalone CLI build is not reproducible')
}
if (packedClient !== await readFile('packages/dsh-kg/lib/client.js', 'utf8')) {
  throw new Error('browser client build is not reproducible')
}
if (packedNotices !== await readFile('packages/dsh-kg/THIRD_PARTY_NOTICES', 'utf8')) {
  throw new Error('generated THIRD_PARTY_NOTICES is not reproducible')
}

const readmePaths = ['README.md', 'README.zh.md']
const forbiddenReadme = /实施计划|迭代计划|路线图|第一阶段|第二阶段|origin\/main|implementation plan|iteration history|roadmap|test matrix|DSH_KG_ENV_FILE/iu
for (const filename of readmePaths) {
  const contents = readPackedFile(filename)
  if (!contents.includes('dsh plugin --profile web exec dsh-kg setup')
    || !contents.includes('dsh plugin --profile web exec dsh-kg doctor')) {
    throw new Error(`${filename} is missing the quick setup or doctor command`)
  }
  if (!contents.includes('dsh plugin --profile web exec dsh-kg setup ./agent-connection.json')) {
    throw new Error(`${filename} does not anchor the exported connection file to the invoking directory`)
  }
  if (/^dsh-kg (?:setup|doctor)/gmu.test(contents)) throw new Error(`${filename} contains an unreachable bare dsh-kg command`)
  if (forbiddenReadme.test(contents)) throw new Error(`${filename} contains advanced or planning content`)
}

for (const filename of ['README.md', 'README.zh.md', 'docs/embedded.md']) {
  const source = await readFile(join('packages/dsh-kg', filename), 'utf8')
  const packed = readPackedFile(filename)
  if (packed !== source) throw new Error(`packed ${filename} differs from the source file`)
}

const installation = await mkdtemp(join(tmpdir(), 'dsh-kg-profile-smoke-'))
const isolatedHome = join(installation, 'home')
const isolatedDshHome = join(installation, 'dsh-home')
await mkdir(isolatedHome)
await mkdir(isolatedDshHome)
const connectionFile = join(installation, 'isolated-kg-connection.json')
await writeFile(connectionFile, `${JSON.stringify({
  schemaVersion: 1,
  name: 'Pack smoke KG',
  apiUrl: 'http://127.0.0.1:65534/api/v1',
  mcpUrl: 'http://127.0.0.1:65534/mcp/',
  accessToken: 'kg_local_pack_smoke',
  defaultSourceId: null,
}, null, 2)}\n`)
const profileEnvironment = {
  ...process.env,
  HOME: isolatedHome,
  DSH_HOME: isolatedDshHome,
  XDG_CACHE_HOME: join(isolatedHome, '.cache'),
  XDG_CONFIG_HOME: join(isolatedHome, '.config'),
  XDG_DATA_HOME: join(isolatedHome, '.local', 'share'),
  KG_DSH_CONNECTION_FILE: connectionFile,
}
const profileDir = join(isolatedDshHome, 'profiles', 'web')
const windows = process.platform === 'win32'
const { resolveCliHostInstallation } = await import('../packages/dsh-kg/lib/cli/host-profile.js')
const hostCommand = process.env.DSH_BIN ?? 'dsh'
const host = resolveCliHostInstallation(profileDir, {
  ...profileEnvironment,
  DSH_BIN: windows && hostCommand === 'dsh' ? 'dsh.cmd' : hostCommand,
  PATH: [process.env.PATH, dirname(process.execPath)].filter(Boolean).join(delimiter),
})
const hostRequire = createRequire(host.anchor)
const { bin } = hostRequire(host.anchor)
const dsh = resolve(dirname(host.anchor), typeof bin === 'string' ? bin : bin.dsh)
const dshVersion = spawnSync(process.execPath, [dsh, '--version'], { encoding: 'utf8', env: profileEnvironment })
if (dshVersion.error !== undefined) throw dshVersion.error
const actualDshVersion = dshVersion.stdout?.trim()
if (dshVersion.status !== 0 || !actualDshVersion) {
  throw new Error(
    `check:pack requires a working dsh CLI, got ${dshVersion.stderr?.trim() || actualDshVersion || `exit ${dshVersion.status}`}; `
    + 'set DSH_BIN to the host version being validated',
  )
}
assert.equal(actualDshVersion, host.version, 'DSH CLI and its installed package disagree')

function installBundle(...paths) {
  execFileSync(process.execPath, [dsh, 'plugin', '--profile', 'web', 'add', ...paths], {
    cwd: installation,
    env: profileEnvironment,
    stdio: 'inherit',
  })
}
installBundle(archivePath)

function profileExec(args) {
  return spawnSync(process.execPath, [dsh, 'plugin', '--profile', 'web', 'exec', 'dsh-kg', ...args], {
    cwd: installation,
    encoding: 'utf8',
    env: profileEnvironment,
  })
}

function assertModuleResolution(command, result) {
  if (result.error !== undefined) throw result.error
  const output = `${result.stdout ?? ''}\n${result.stderr ?? ''}`
  if (/ERR_MODULE_NOT_FOUND|Cannot find package|MODULE_NOT_FOUND/iu.test(output)) {
    throw new Error(`installed dsh-kg ${command} has an unresolved runtime dependency:\n${output}`)
  }
  return output
}

const help = profileExec(['--help'])
const helpOutput = assertModuleResolution('--help', help)
if (help.status !== 0) throw new Error(`installed dsh-kg --help exited ${help.status}: ${helpOutput}`)
if (!helpOutput.includes('dsh-kg setup') || !helpOutput.includes('dsh-kg doctor')) {
  throw new Error('installed dsh-kg --help returned no command help')
}
const setup = profileExec(['setup', '--url', 'http://127.0.0.1:65534'])
const setupOutput = assertModuleResolution('setup', setup)
if (!setupOutput.includes('KG 未就绪') && !setupOutput.includes('连接 KG 失败')) {
  throw new Error(`installed dsh-kg setup did not reach connection handling:\n${setupOutput}`)
}
const doctor = profileExec(['doctor'])
const doctorOutput = assertModuleResolution('doctor', doctor)
if (!doctorOutput.includes('KG 未就绪') && !doctorOutput.includes('KG 检查失败')) {
  throw new Error(`installed dsh-kg doctor did not reach connection handling:\n${doctorOutput}`)
}
const setupRuntime = spawnSync(process.execPath, [
  dsh, 'plugin', '--profile', 'web', 'exec', 'node',
  'node_modules/@aimlab/dsh-kg/scripts/setup-runtime.mjs', '--help',
], {
  cwd: installation,
  encoding: 'utf8',
  env: profileEnvironment,
})
if (setupRuntime.stderr.includes('MODULE_NOT_FOUND')) throw new Error('profile-relative setup-runtime path is not resolvable')
if (setupRuntime.status === 0 || !setupRuntime.stderr.includes('--python is required')) {
  throw new Error('installed setup-runtime did not start from the profile-relative package path')
}

// Persist a connection before invoking the installed standalone CLI. An unreachable
// setup probe alone never reads a saved profile and misses bundle-version regressions.
const { createCliRuntime } = await import('../packages/dsh-kg/lib/cli/runtime.js')
const runtime = await createCliRuntime({ dshHome: isolatedDshHome, profileDir })
try { await runtime.store.save(JSON.parse(await readFile(connectionFile, 'utf8'))) } finally { await runtime.dispose() }
const savedDoctor = profileExec(['doctor'])
const savedDoctorOutput = assertModuleResolution('saved doctor', savedDoctor)
if (!savedDoctorOutput.includes('KG 未就绪') || /profile containing dsh-kg|incompatible with dsh/iu.test(savedDoctorOutput)) {
  throw new Error(`installed standalone CLI cannot read its saved selected-profile connection:\n${savedDoctorOutput}`)
}
const savedPatch = await readFile(join(profileDir, 'cordis.patch.yml'), 'utf8')
if (savedPatch.includes('kg_local_pack_smoke') || !savedPatch.includes('127.0.0.1:65534')) {
  throw new Error('saved profile omitted endpoints or leaked the bearer token')
}
const installedManifestPath = join(profileDir, 'node_modules', '@aimlab', 'dsh-kg', 'package.json')
// pnpm can hard-link this file to its store and other profiles. Only replace our directory entry.
const originalManifestPath = `${installedManifestPath}.original`
await rename(installedManifestPath, originalManifestPath)
try {
  const incompatible = JSON.parse(await readFile(originalManifestPath, 'utf8'))
  incompatible.engines.dsh = '>=1.0.0'
  await writeFile(installedManifestPath, `${JSON.stringify(incompatible, null, 2)}\n`, { flag: 'wx' })
  const rejected = profileExec(['doctor'])
  const rejectedOutput = assertModuleResolution('incompatible host doctor', rejected)
  if (rejected.status === 0 || !rejectedOutput.includes(`incompatible with dsh ${actualDshVersion}`)) {
    throw new Error(`standalone CLI admitted a bundle whose engines.dsh excludes the actual host:\n${rejectedOutput}`)
  }
} finally { await rename(originalManifestPath, installedManifestPath) }

const webArgs = ['--profile', 'web', '--no-open', '--port', '0']
// A cold Windows host loads the installed profile before announcing its port.
// Keep the port probe and shutdown deadlines independent of startup.
const webStartupTimeoutMs = windows ? 90_000 : 30_000

function withTimeout(promise, milliseconds, message) {
  let timer
  const timeout = new Promise((_, reject) => { timer = setTimeout(() => reject(new Error(message)), milliseconds) })
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer))
}

function webPortIsOpen(port) {
  return new Promise((resolve, reject) => {
    const socket = connect({ host: '127.0.0.1', port })
    socket.setTimeout(3000, () => socket.destroy(new Error('timed out probing the Web port')))
    socket.once('connect', () => { socket.destroy(); resolve(true) })
    socket.once('error', error => error.code === 'ECONNREFUSED' ? resolve(false) : reject(error))
  })
}

const shutdownModule = 'data:text/javascript,' + encodeURIComponent(`
// Windows child.kill('SIGTERM') forcibly terminates Node. The private IPC
// channel lets the actual DSH process run its registered shutdown handler.
function shutdown() {
  process.off('message', handleMessage)
  process.off('disconnect', shutdown)
  if (!process.emit('SIGTERM', 'SIGTERM')) throw new Error('DSH has no SIGTERM shutdown handler')
}

function handleMessage(message) {
  if (message === 'shutdown') shutdown()
}

process.on('message', handleMessage)
process.once('disconnect', shutdown)
process.channel.unref()
`)

async function checkWebProfile(expectInvalidMode) {
  const label = expectInvalidMode ? 'Web profile with invalid mode' : 'installed Web profile'
  const args = windows ? ['--import', shutdownModule] : []
  const child = spawn(process.execPath, [...args, dsh, ...webArgs], {
    cwd: installation, env: profileEnvironment,
    stdio: windows ? ['ignore', 'pipe', 'pipe', 'ipc'] : ['ignore', 'pipe', 'pipe'],
  })
  const closed = new Promise(resolve => child.once('close', (code, signal) => resolve({ code, signal })))
  const ready = Promise.withResolvers()
  child.once('error', ready.reject)
  let output = ''
  let port
  let invalidEntry = false
  function record(line) {
    output = (output + line.replace(/([?&]token=)[^&\s]+/giu, '$1[redacted]') + '\n').slice(-2 * 1024 * 1024)
    const announced = /^dsh web: http:\/\/127\.0\.0\.1:(\d+)(?:[/?\s]|$)/u.exec(line)
    if (announced) port = Number(announced[1])
    invalidEntry ||= /dsh-kg[^\n]*(?:ValidationError|invalid config)/iu.test(output) && /mode[^\n]*invalid/iu.test(output)
    if (port && (!expectInvalidMode || invalidEntry)) ready.resolve({ port })
  }
  for (const stream of [child.stdout, child.stderr]) {
    createInterface({ input: stream, crlfDelay: Infinity }).on('line', record)
  }

  try {
    const waitingFor = expectInvalidMode ? 'readiness and the inactive-plugin diagnostic' : 'readiness'
    const first = await withTimeout(
      Promise.race([ready.promise, closed]), webStartupTimeoutMs, 'timed out waiting for ' + waitingFor,
    )
    if ('code' in first) {
      // Some hosts reject the invalid configuration before starting the Web server.
      if (expectInvalidMode && invalidEntry && !port && first.code > 0 && first.signal === null) return
      throw new Error('exited before ' + waitingFor + ' (code ' + first.code + ', signal ' + first.signal + ')')
    }
    if (!await webPortIsOpen(port)) throw new Error('announced a Web port that is not listening')
    if (windows) {
      await new Promise((resolve, reject) => child.send('shutdown', error => error ? reject(error) : resolve()))
    } else if (!child.kill('SIGTERM')) throw new Error('exited before shutdown could be requested')
    const { code, signal } = await withTimeout(closed, 10_000, 'timed out waiting for graceful shutdown')
    if (code !== 0 || signal !== null) throw new Error('did not stop gracefully (code ' + code + ', signal ' + signal + ')')
  } catch (error) {
    throw new Error(label + ': ' + error.message + '\n' + output, { cause: error })
  } finally {
    if (child.pid && child.exitCode === null && child.signalCode === null) {
      child.kill('SIGKILL')
      await withTimeout(closed, 5000, label + ' did not exit after forced cleanup')
    }
    if (port && await webPortIsOpen(port)) throw new Error(label + ' left port ' + port + ' listening')
  }
}

const { composeEntries, createRuntimeResolution, loadProfileDirectory } = await import(pathToFileURL(hostRequire.resolve('@deepseek-ai/dsh-app-boot')).href)
if (withWebIntegrations) {
  const brand = JSON.parse(await readFile('../dsh-brand/package.json', 'utf8'))
  const brandArchive = `aimlab-dsh-brand-${brand.version}.tgz`
  await copyFile(join('../dsh-brand/artifacts', brandArchive), join(destination, brandArchive))
  installBundle(join(destination, brandArchive))
  const preset = JSON.parse(await readFile('../dsh-no-web-search-preset/package.json', 'utf8'))
  runPnpm(['--dir', '../dsh-no-web-search-preset', 'pack', '--pack-destination', destination], { stdio: 'inherit' })
  installBundle(join(destination, `aimlab-dsh-no-web-search-preset-${preset.version}.tgz`))
}
const loadedProfile = loadProfileDirectory('dsh-kg-pack', profileDir, host.anchor)
assert.deepEqual(loadedProfile.skippedBundles, [], 'The host skipped a bundle in the clean Web profile')
if (withWebIntegrations) {
  for (const name of ['@aimlab/dsh-brand', '@aimlab/dsh-no-web-search-preset']) {
    const layer = loadedProfile.layers.find(entry => entry.packageName === name)
    assert.ok(layer, `Missing Web bundle ${name}`)
    const installed = JSON.parse(await readFile(join(layer.packageDir, 'package.json'), 'utf8'))
    // The headline slot and progress-updates plugin first ship in DSH 0.4.
    assert.equal(installed.engines.dsh, '>=0.4.0-rc.1 <1.0.0-0', `${name} requires the DSH 0.4 Web host`)
  }
  const rows = composeEntries([...loadedProfile.layers.map(layer => layer.patches), loadedProfile.patches])
  const row = id => rows.find(entry => entry.id === id)
  assert.equal(row('dsh-brand').name, '@aimlab/dsh-brand')
  assert.ok(!row('dsh-brand').disabled)
  assert.equal(row('ui-brand-official').disabled, true)
  assert.equal(row('agent-preset-registry').config.default, 'standard')

  // Keep the full host preset, including platform guards and newly added tools.
  const expected = structuredClone(row('preset-standard').config.plugins)
  const preset = row('preset-no-web-search').config
  assert.equal(preset.id, 'no-web-search')
  const web = expected.find(plugin => plugin.id === 'tool-web')
  web.config = { ...web.config, search: false, fetch: false }
  const persona = expected.find(plugin => plugin.id === 'persona')
  const prefix = preset.plugins.find(plugin => plugin.id === 'persona').config.prefix
  assert.ok(prefix.startsWith(persona.config.prefix))
  persona.config.prefix = prefix
  assert.deepEqual(preset.plugins, expected)
  process.stdout.write('verified brand and no-web-search against the installed standard preset\n')
}

await checkWebProfile(false)
if (withWebIntegrations) {
  // Keep customer archives out of the public release directory. Exercise an
  // existing profile with the original unqualified brand and a saved KG link.
  const { packEdition } = await import('../../dsh-brand/scripts/pack.mjs')
  const { selectEditionPlugins } = await import('../../dsh-brand/scripts/edition.mjs')
  const ids = ['a', 'b', 'default']
  installBundle(...ids.map(id => packEdition(resolve('../../editions', id, 'profile.json'), id)))
  const installed = JSON.parse(await readFile(join(profileDir, 'package.json'), 'utf8'))
  for (const id of ids) assert.ok(installed.dependencies[`@aimlab/dsh-brand-${id}`])
  const { Context } = hostRequire('@deepseek-ai/cordis')
  const { SkillRegistry } = hostRequire('@deepseek-ai/dsh-skill')
  const ctx = new Context()
  const registry = ctx.plugin(SkillRegistry)
  await registry
  for (const id of ids) {
    await selectEditionPlugins(profileDir, id)
    const selected = loadProfileDirectory('dsh-kg-pack', profileDir, host.anchor)
    assert.deepEqual(selected.skippedBundles, [])
    const rows = composeEntries([...selected.layers.map(layer => layer.patches), selected.patches])
    const brands = rows.filter(row => row.name?.startsWith('@aimlab/dsh-brand') && !row.disabled)
    assert.deepEqual(brands.map(row => [row.id, row.name]), [[`dsh-brand-${id}`, `@aimlab/dsh-brand-${id}`]])
    assert.ok(rows.some(row => row.id === 'preset-no-web-search'))
    assert.ok(rows.some(row => row.id === 'dsh-kg' && !row.disabled))
    assert.equal(await readFile(join(profileDir, 'cordis.patch.yml'), 'utf8'), savedPatch)
    assert.deepEqual(JSON.parse(await readFile(join(profileDir, 'package.json'), 'utf8')).dependencies, installed.dependencies)
    // Exercise both discovery paths on the installed archive, including disposal
    // in the same registry before the user enables a different customer.
    const dir = selected.layers.find(layer => layer.packageName === brands[0].name).packageDir
    const reader = ctx.plugin(hostRequire('@deepseek-ai/dsh-skill-filesystem'), {
      includeDefaultRoots: false, customSkillDirs: [join(dir, 'skills')], watch: false,
    })
    await reader
    const expected = await ctx.skills.get('kg-knowledge-qa')
    assert.ok(expected)
    await reader.dispose()
    const plugin = ctx.plugin(await import(pathToFileURL(join(dir, 'index.js')).href))
    await plugin
    const skill = await ctx.skills.get('kg-knowledge-qa')
    assert.equal(skill?.description, expected.description)
    assert.equal(skill?.content, expected.content.trim())
    assert.deepEqual(skill.invocation, { modelInvocable: true, userInvocable: true })
    assert.equal(skill.content.includes('kg_search_pcd'), id === 'b')
    await plugin.dispose()
    assert.equal(await ctx.skills.get('kg-knowledge-qa'), undefined)
  }
  await registry.dispose()
  process.stdout.write('verified co-installed edition brands and their QA skills in the same Web profile\n')
}
await writeFile(join(profileDir, 'cordis.patch.yml'), '- id: dsh-kg\n  config:\n    mode: invalid\n')
await checkWebProfile(true)
process.stdout.write('verified invalid-mode plugin rejection\n')

async function collectCordisTargets(directory, targets) {
  for (const entry of await readdir(directory, { withFileTypes: true })) {
    const path = join(directory, entry.name)
    if (entry.name === 'cordis' && path.includes(`${join('node_modules', '@deepseek-ai')}`)) {
      targets.add(await realpath(path))
      continue
    }
    if (entry.isDirectory() && !entry.isSymbolicLink()) await collectCordisTargets(path, targets)
  }
}

// Host packages may be supplied by the runtime resolver without physical links in the profile.
const resolution = await createRuntimeResolution({ installAnchor: host.anchor, profile: loadedProfile, home: isolatedDshHome })
const cordisTargets = new Set()
await collectCordisTargets(join(isolatedDshHome, 'profiles'), cordisTargets)
for (const entry of resolution.entries) if (entry.name === '@deepseek-ai/cordis') cordisTargets.add(await realpath(entry.packageDir))
if (cordisTargets.size !== 1) {
  throw new Error(`installed profile resolved ${cordisTargets.size} Cordis service identities: ${[...cordisTargets].join(', ')}`)
}
const [cordisTarget] = cordisTargets
if (cordisTarget.includes(join(profileDir, 'node_modules', '.pnpm'))) {
  throw new Error(`installed dsh-kg brought a private Cordis runtime into the profile: ${cordisTarget}`)
}
process.stdout.write(`verified ${archive}: ${entries.length} entries with dsh ${actualDshVersion}, saved standalone CLI, incompatible host refusal and shared Cordis identity\n`)
