import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { copyFile, mkdir, mkdtemp, rename, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { dshPackages, verifyDshPackages } from '../dsh-release-assets.mjs';

async function archives(t, author = 'aimlab') {
  const root = await mkdtemp(path.join(os.tmpdir(), 'aim-dsh-test-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const directory = path.join(root, 'assets');
  await mkdir(directory);
  await mkdir(path.join(root, 'package'));
  for (const { name, version, filename } of dshPackages) {
    const manifest = { name, version, author, dsh: { bundle: { patch: './cordis.patch.yml' } } };
    await writeFile(path.join(root, 'package/package.json'), JSON.stringify(manifest));
    execFileSync('tar', ['-czf', filename, '-C', '..', 'package'], { cwd: directory });
  }
  return directory;
}

test('release notes link each package at its own version under the application tag', async (t) => {
  const directory = await archives(t);
  const url = 'https://github.com/boyanilu/AIM-Knowledge-Base/releases/download/v9.8.7';
  const notes = execFileSync(process.execPath, ['scripts/dsh-release-assets.mjs', directory, url], {
    cwd: new URL('../../', import.meta.url), encoding: 'utf8',
  });
  assert.equal(dshPackages.length, 3);
  for (const { name, version } of dshPackages) {
    assert.ok(name.startsWith('@aimlab/'));
    const filename = `${name.slice(1).replace('/', '-')}-${version}.tgz`;
    assert.ok(notes.includes(`[${filename}](${url}/${filename})`));
    assert.ok(notes.includes(`dsh plugin --profile web add ./${filename}`));
  }
});

test('publication rejects correctly named DSH packages from a different author', async (t) => {
  const directory = await archives(t, 'other');
  assert.throws(() => verifyDshPackages(directory), /Unexpected DSH package/);
});

test('publication rejects extra, missing, misnamed and swapped packages', async (t) => {
  const directory = await archives(t);
  const [kg, brand] = dshPackages.map(({ filename }) => path.join(directory, filename));
  const extra = path.join(directory, 'stale.tgz');
  await copyFile(brand, extra);
  assert.throws(() => verifyDshPackages(directory), /exactly three/);
  await rm(kg);
  assert.throws(() => verifyDshPackages(directory), /Missing DSH archive/);
  await rename(extra, kg);
  assert.throws(() => verifyDshPackages(directory), /Unexpected DSH package/);
  await rm(kg);
  assert.throws(() => verifyDshPackages(directory), /exactly three/);
});
