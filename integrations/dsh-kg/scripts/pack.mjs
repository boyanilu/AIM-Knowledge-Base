import { execFileSync } from 'node:child_process'
import { mkdir, readFile, stat } from 'node:fs/promises'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'

// A pnpm lifecycle provides the CLI entry point, including on Windows where pnpm is a .cmd shim.
function runPnpm(args, options) {
  const cli = process.env.npm_execpath
  if (cli && /pnpm\.[cm]?js$/iu.test(cli)) return execFileSync(process.execPath, [cli, ...args], options)
  return execFileSync('pnpm', args, options)
}

const root = fileURLToPath(new URL('..', import.meta.url))
const packageDir = join(root, 'packages', 'dsh-kg')
const destination = join(root, 'artifacts')
const manifest = JSON.parse(await readFile(join(packageDir, 'package.json'), 'utf8'))
runPnpm(['run', 'build'], { cwd: root, stdio: 'inherit' })
await mkdir(destination, { recursive: true })
runPnpm(['--dir', packageDir, 'pack', '--pack-destination', destination], { stdio: 'inherit' })
const archive = join(destination, `zleap-ai-dsh-kg-${manifest.version}.tgz`)
await stat(archive)
console.log(`Install with: dsh plugin --profile web add ${archive}`)
