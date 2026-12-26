import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { cliPackage, verifyCliPackage } from '../cli-release-asset.mjs';

async function archive(t) {
  const root = await mkdtemp(path.join(os.tmpdir(), 'aim-cli-release-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const directory = path.join(root, 'cli');
  const skill = path.join(root, 'package/dist/skills/aimkb-cli/SKILL.md');
  await mkdir(directory);
  await mkdir(path.dirname(skill), { recursive: true });
  await writeFile(skill, 'CLI skill');
  await writeFile(path.join(root, 'package/dist/cli.js'), 'CLI entry');
  const { name, version, filename } = cliPackage;
  const pack = async (changes = {}) => {
    const manifest = { name, version, author: 'aimlab', bin: { aimkb: 'dist/cli.js' }, ...changes };
    await writeFile(path.join(root, 'package/package.json'), JSON.stringify(manifest));
    execFileSync('tar', ['-czf', filename, '-C', '..', 'package'], { cwd: directory });
  };
  return { directory, pack, skill };
}

test('release notes offer the versioned CLI and its npm installation command', async (t) => {
  const { directory, pack } = await archive(t);
  await pack();
  const url = 'https://github.com/boyanilu/AIM-Knowledge-Base/releases/download/v9.8.7';
  const notes = execFileSync(process.execPath, ['scripts/cli-release-asset.mjs', directory, url], {
    cwd: new URL('../../', import.meta.url), encoding: 'utf8',
  });
  const filename = `aimlab-aimkb-cli-${cliPackage.version}.tgz`;
  assert.ok(notes.includes(`[${filename}](${url}/${filename})`));
  assert.ok(notes.includes(`npm install -g --ignore-scripts ./${filename}`));
  assert.ok(notes.includes('aimkb --json version'));
});

test('CLI publication rejects stale archives, wrong manifests and a missing skill', async (t) => {
  const { directory, pack, skill } = await archive(t);
  for (const changes of [{ name: '@other/cli' }, { author: 'other' }, { version: '0.0.0-local' }, { bin: { aimkb: 'other.js' } }]) {
    await pack(changes);
    assert.throws(() => verifyCliPackage(directory), /Unexpected CLI package/);
  }
  await rm(skill);
  await pack();
  assert.throws(() => verifyCliPackage(directory), /SKILL.md/);
  await writeFile(path.join(directory, 'extra.tgz'), 'stale');
  assert.throws(() => verifyCliPackage(directory), /Expected only/);
});
