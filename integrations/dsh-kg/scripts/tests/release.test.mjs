import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'
import workspace from '../../package.json' with { type: 'json' }
import manifest from '../../packages/dsh-kg/package.json' with { type: 'json' }
import { validateRelease } from '../check-release.mjs'

const tag = `dsh-kg-v${manifest.version}`

test('uses the plugin version for the release tag, workspace and latest changelog entry', async () => {
  const changelog = await readFile(new URL('../../packages/dsh-kg/CHANGELOG.md', import.meta.url), 'utf8')
  assert.equal(validateRelease(tag, manifest), manifest.version)
  assert.equal(workspace.version, manifest.version)
  assert.equal(changelog.match(/^## (.+)$/mu)?.[1], `${manifest.name} ${manifest.version}`)
})

test('rejects KG desktop release tags and plugin version mismatches', () => {
  const expected = { message: `Plugin release tag must be ${tag}` }
  assert.throws(() => validateRelease(`v${manifest.version}`, manifest), expected)
  assert.throws(() => validateRelease('dsh-kg-v0.0.2', manifest), expected)
})

test('rejects an unintended npm package or public manifest', () => {
  assert.throws(() => validateRelease(tag, { ...manifest, name: 'kg' }), /package name/)
  assert.throws(() => validateRelease(tag, { ...manifest, private: false }), /private/)
})

test('rejects unstable versions rather than silently publishing them as npm latest', () => {
  const version = `${manifest.version}-alpha.1`
  assert.throws(() => validateRelease(`dsh-kg-v${version}`, { ...manifest, version }), /stable/)
})
