import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdtemp, writeFile, rm, readFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import test from 'node:test';
import { dshPackages } from '../dsh-release-assets.mjs';

const root = new URL('../../', import.meta.url);
const script = new URL('../desktop-update-feed.mjs', import.meta.url);
const repository = 'boyanilu/AIM-Knowledge-Base';
const installers = ['SAG-0.0.4-mac-arm64.zip', 'SAG-0.0.4-mac-arm64.dmg', 'AIM-Knowledge-Base-Setup-0.0.4-win-x64.exe'];

function builder(env) {
  return spawnSync(process.execPath, ['-e', 'console.log(JSON.stringify(require("./apps/desktop/electron-builder.config.cjs").publish))'], {
    cwd: root, encoding: 'utf8', env: { ...process.env, SAG_UPDATE_BASE_URL: '', SAG_UPDATE_GITHUB_REPOSITORY: '', ...env },
  });
}

test('official packages discover only the separate manual feed', () => {
  const result = builder({ SAG_UPDATE_GITHUB_REPOSITORY: repository });
  assert.equal(result.status, 0, result.stderr);
  assert.deepEqual(JSON.parse(result.stdout), {
    provider: 'generic', url: `https://github.com/${repository}/releases/download/desktop-manual-updates`,
    useMultipleRangeRequest: false,
  });
});

test('self-hosted feed remains available and conflicting providers are rejected', () => {
  assert.equal(JSON.parse(builder({ SAG_UPDATE_BASE_URL: 'https://updates.example/sag/' }).stdout).url, 'https://updates.example/sag');
  assert.notEqual(builder({ SAG_UPDATE_BASE_URL: 'https://updates.example/sag', SAG_UPDATE_GITHUB_REPOSITORY: repository }).status, 0);
  assert.notEqual(builder({ SAG_UPDATE_GITHUB_REPOSITORY: '../SAG' }).status, 0);
});

async function fixture(t) {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'aim-manual-feed-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  for (const filename of installers) {
    await writeFile(path.join(dir, filename), `signed payload ${filename}`);
  }
  await writeFile(path.join(dir, 'SHA256SUMS.txt'), 'test checksums\n');
  return dir;
}

test('manual feed uses immutable release assets and correct SHA512 integrity metadata', async (t) => {
  const { buildManualFeed } = await import(script);
  const dir = await fixture(t);
  const feed = await buildManualFeed({ assetsDir: dir, repository, tag: 'v0.0.4' });
  for (const [name, count] of [['latest-mac.yml', 2], ['latest.yml', 1]]) {
    const info = JSON.parse(feed[name]);
    assert.equal(info.version, '0.0.4');
    assert.equal(info.releaseName, 'AIM Knowledge Base v0.0.4');
    assert.equal(info.files.length, count);
    for (const file of info.files) {
      const filename = decodeURIComponent(new URL(file.url).pathname.split('/').at(-1));
      const payload = `signed payload ${filename}`;
      assert.equal(file.url, `https://github.com/${repository}/releases/download/v0.0.4/${filename}`);
      assert.equal(file.sha512, createHash('sha512').update(payload).digest('base64'));
      assert.equal(file.size, Buffer.byteLength(payload));
    }
    assert.equal(info.path, info.files[0].url);
    assert.equal(info.sha512, info.files[0].sha512);
  }
});

test('invalid targets, empty or incomplete payloads fail before publication', async (t) => {
  const { buildManualFeed } = await import(script);
  const dir = await fixture(t);
  for (const tag of ['../main', 'v0.0.4-beta', 'v0.0.04', '0.0.4']) {
    await assert.rejects(buildManualFeed({ assetsDir: dir, repository, tag }), /Expected stable/);
  }
  await assert.rejects(buildManualFeed({ assetsDir: dir, repository: '../SAG', tag: 'v0.0.4' }), /Invalid GitHub/);
  await writeFile(path.join(dir, 'AIM-Knowledge-Base-Setup-0.0.4-win-x64.exe'), '');
  await assert.rejects(buildManualFeed({ assetsDir: dir, repository, tag: 'v0.0.4' }), /empty release payload/);
});

const stableRelease = { draft: false, prerelease: false, assets: [] };
const dshRelease = { ...stableRelease, assets: dshPackages.map(({ filename }) => ({ name: filename, state: 'uploaded' })) };
const desktopRelease = {
  ...stableRelease, assets: [...dshRelease.assets, ...['SHA256SUMS.txt', ...installers].map((name) => ({ name, state: 'uploaded' }))],
};
const updateChannel = { draft: false, prerelease: true, assets: [{ name: 'latest.yml' }, { name: 'latest-mac.yml' }] };

async function publication(t, {
  target = repository, channel = updateChannel, published = stableRelease,
  remoteChecksums = 'test checksums\n', uploadFailures = 0, failInstallers = false,
} = {}) {
  const { publishDesktopRelease } = await import(script);
  const assetsDir = await fixture(t);
  const calls = [];
  const uploaded = [];
  let failures = uploadFailures;
  const run = async (args) => {
    calls.push(args);
    if (args[0] === 'api') {
      if (args[1] === `repos/${target}/releases/tags/desktop-manual-updates`) return channel && JSON.stringify(channel);
      if (args[1] === `repos/${target}/releases/tags/v0.0.4`) return published && JSON.stringify(published);
      throw new Error(`Unexpected API call ${args}`);
    }
    if (args[1] === 'download') {
      const dir = args[args.indexOf('--dir') + 1];
      const filename = args[args.indexOf('--pattern') + 1];
      await writeFile(path.join(dir, filename), filename === 'SHA256SUMS.txt' ? remoteChecksums : 'previous metadata');
    }
    if (args[1] === 'upload' && args[2] === 'v0.0.4' && failInstallers && !args[3].endsWith('SHA256SUMS.txt')) {
      throw new Error('interrupted installer upload');
    }
    if (args[1] === 'upload' && args[2] === 'desktop-manual-updates') {
      uploaded.push(await readFile(args[3], 'utf8'));
      if (failures-- > 0) throw new Error('simulated interrupted upload');
    }
    return '';
  };
  let error;
  try { await publishDesktopRelease({ repository: target, tag: 'v0.0.4', assetsDir, run }); }
  catch (value) { error = value; }
  return { calls, error, uploaded };
}

test('publication rejects another repository before calling GitHub', async (t) => {
  const { calls, error } = await publication(t, { target: 'Zleap-AI/SAG' });
  assert.match(error.message, /must target boyanilu\/AIM-Knowledge-Base/);
  assert.equal(calls.length, 0);
});

test('manual publication preserves the three DSH packages when attaching installers', async (t) => {
  const { calls, error } = await publication(t, { target: repository.toLowerCase(), channel: null, published: dshRelease });
  assert.equal(error, undefined);
  const writes = calls.filter((args) => args[0] === 'release');
  assert.deepEqual(writes.map((args) => args.slice(1, 3)), [
    ['upload', 'v0.0.4'], ['upload', 'v0.0.4'], ['create', 'desktop-manual-updates'],
  ]);
  assert.equal(path.basename(writes[0][3]), 'SHA256SUMS.txt');
  assert.deepEqual(writes[1].slice(3, writes[1].indexOf('--repo')).map((file) => path.basename(file)), [...installers].sort());
  assert.ok(writes.every((args) => !args.includes('--clobber')));
  assert.deepEqual(writes[2].slice(3, writes[2].indexOf('--repo')).map((file) => path.basename(file)).sort(),
    ['latest-mac.yml', 'latest.yml']);
  assert.ok(writes[2].includes('--prerelease'));
  assert.ok(writes[2].includes('--latest=false'));
});

test('a failed installer upload leaves the channel untouched and a retry only adds missing files', async (t) => {
  const failed = await publication(t, { failInstallers: true });
  assert.match(failed.error.message, /interrupted installer/);
  assert.equal(failed.calls.some((args) => args[2] === 'desktop-manual-updates'), false);
  const partial = { ...desktopRelease, assets: desktopRelease.assets.slice(0, -1) };
  const retry = await publication(t, { published: partial });
  assert.equal(retry.error, undefined);
  const upload = retry.calls.find((args) => args[1] === 'upload' && args[2] === 'v0.0.4');
  assert.deepEqual(upload.slice(3, upload.indexOf('--repo')).map((file) => path.basename(file)), [installers.at(-1)]);
  assert.equal(upload.includes('--clobber'), false);
});

test('invalid channel or existing release status blocks publication', async (t) => {
  for (const options of [
    { channel: stableRelease }, { channel: { ...updateChannel, draft: true } },
    { published: null }, { published: updateChannel }, { published: { ...stableRelease, draft: true } },
  ]) {
    const { calls, error } = await publication(t, options);
    assert.match(error.message, options.channel ? /published prerelease/ : /published stable release/);
    assert.equal(calls.some((args) => ['create', 'upload', 'edit'].includes(args[1])), false);
  }
});

test('publication retry resumes feed upload without overwriting a verified version release', async (t) => {
  const { calls, error } = await publication(t, { published: desktopRelease });
  assert.equal(error, undefined);
  assert.equal(calls.some((args) => args[1] === 'create'), false);
  const uploads = calls.filter((args) => args[1] === 'upload');
  assert.equal(uploads.length, 1);
  assert.equal(uploads[0][2], 'desktop-manual-updates');
  assert.ok(uploads[0].includes('--clobber'));
});

test('unverified or conflicting assets block both installer and feed uploads', async (t) => {
  for (const [published, reason] of [
    [desktopRelease, /checksums differ/],
    [{ ...stableRelease, assets: [{ name: 'unknown.zip', state: 'uploaded' }] }, /no checksum manifest/],
    [{ ...stableRelease, assets: dshRelease.assets.slice(1) }, /no checksum manifest/],
    [{ ...stableRelease, assets: [...dshRelease.assets, { name: 'extra.tgz', state: 'uploaded' }] }, /no checksum manifest/],
    [{ ...stableRelease, assets: [{ name: 'SHA256SUMS.txt', state: 'starter' }] }, /Incomplete release asset/],
  ]) {
    const { calls, error } = await publication(t, { published, remoteChecksums: 'different artifacts' });
    assert.match(error.message, reason);
    assert.equal(calls.some((args) => ['create', 'upload', 'edit'].includes(args[1])), false);
  }
});

test('transient metadata upload failure is retried', async (t) => {
  const { calls, error } = await publication(t, { published: desktopRelease, uploadFailures: 1 });
  assert.equal(error, undefined);
  assert.equal(calls.filter((args) => args[1] === 'upload').length, 2);
});

test('exhausted metadata upload restores previous files and reports the failed publication', async (t) => {
  const { error, uploaded } = await publication(t, { uploadFailures: 3 });
  assert.ok(error);
  assert.equal(uploaded.length, 4);
  assert.equal(uploaded.at(-1), 'previous metadata');
});
