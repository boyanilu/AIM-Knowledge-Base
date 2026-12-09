import assert from 'node:assert/strict'
import test from 'node:test'
import { validateRelease } from '../check-release.mjs'

const manifest = {
  name: '@zleap-ai/dsh-kg',
  version: '0.2.0',
  private: true,
}

test('accepts an independent plugin release without using the KG application version', () => {
  assert.equal(validateRelease('dsh-kg-v0.2.0', manifest), '0.2.0')
})

test('rejects KG desktop release tags and plugin version mismatches', () => {
  assert.throws(() => validateRelease('v0.2.0', manifest), /dsh-kg-v0\.2\.0/)
  assert.throws(() => validateRelease('dsh-kg-v0.2.1', manifest), /dsh-kg-v0\.2\.0/)
})

test('rejects an unintended npm package or public manifest', () => {
  assert.throws(() => validateRelease('dsh-kg-v0.2.0', { ...manifest, name: 'kg' }), /package name/)
  assert.throws(() => validateRelease('dsh-kg-v0.2.0', { ...manifest, private: false }), /private/)
})

test('rejects unstable versions rather than silently publishing them as npm latest', () => {
  assert.throws(() => validateRelease('dsh-kg-v0.2.1-alpha.1', { ...manifest, version: '0.2.1-alpha.1' }), /stable/)
})
