import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdtemp, writeFile, rm, readFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import test from 'node:test';
import { cliPackage } from '../cli-release-asset.mjs';
import { dshPackages } from '../dsh-release-assets.mjs';

const root = new URL('../../', import.meta.url);
const script = new URL('../desktop-update-feed.mjs', import.meta.url);
const repository = 'boyanilu/AIM-Knowledge-Base';
const installer = 'AIM-Knowledge-Base-Setup-0.0.4-win-x64.exe';
const hash = createHash('sha512').update('windows installer').digest('base64');
const contents = {
  [installer]: 'windows installer',
  [`${installer}.blockmap`]: 'blockmap',
  'latest.yml': `version: 0.0.4\npath: ${installer}\nsha512: ${hash}\n`,
};
const files = Object.keys(contents);
const checksums = files.map(name =>
  `${createHash('sha256').update(contents[name]).digest('hex')}  ${name}\n`).join('');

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
  for (const [name, content] of Object.entries(contents)) await writeFile(path.join(dir, name), content);
  return dir;
}

test('Windows release hashes only the installer, blockmap and metadata and serves an absolute URL', async (t) => {
  const { prepareWindowsRelease } = await import(script);
  const assetsDir = await fixture(t);
  await writeFile(path.join(assetsDir, 'unrelated.zip'), 'ignore');
  const payload = await prepareWindowsRelease({ assetsDir, repository, tag: 'v0.0.4' });
  assert.deepEqual(payload.files, files);
  assert.equal(payload.checksums, checksums);
  const info = JSON.parse(payload.feed);
  const url = `https://github.com/${repository}/releases/download/v0.0.4/${installer}`;
  assert.equal(info.version, '0.0.4');
  assert.equal(info.releaseName, 'AIM Knowledge Base v0.0.4');
  assert.deepEqual(info.files, [{ url, sha512: hash, size: Buffer.byteLength(contents[installer]) }]);
  assert.equal(info.path, url);
  assert.equal(info.sha512, hash);
});

test('invalid targets, incomplete Windows files and mismatched metadata fail before publication', async (t) => {
  const { prepareWindowsRelease } = await import(script);
  const assetsDir = await fixture(t);
  const prepare = (options = {}) => prepareWindowsRelease({ assetsDir, repository, tag: 'v0.0.4', ...options });
  for (const tag of ['../main', 'v0.0.4-beta', 'v0.0.04', '0.0.4']) {
    await assert.rejects(prepare({ tag }), /Expected stable/);
  }
  await assert.rejects(prepare({ repository: '../SAG' }), /Invalid GitHub/);
  for (const field of ['version', 'path', 'sha512']) {
    await writeFile(path.join(assetsDir, 'latest.yml'), contents['latest.yml'].replace(field + ': ', field + ': wrong'));
    await assert.rejects(prepare(), /metadata does not match/);
  }
  await writeFile(path.join(assetsDir, 'latest.yml'), contents['latest.yml']);
  await writeFile(path.join(assetsDir, installer), '');
  await assert.rejects(prepare(), /empty release payload/);
  await writeFile(path.join(assetsDir, installer), contents[installer]);
  await rm(path.join(assetsDir, installer + '.blockmap'));
  await assert.rejects(prepare(), /ENOENT/);
});

const stableRelease = { draft: false, prerelease: false, assets: [] };
const uploadedAsset = name => ({
  name, state: 'uploaded', size: contents[name] ? Buffer.byteLength(contents[name]) : 100,
  digest: contents[name] && 'sha256:' + createHash('sha256').update(contents[name]).digest('hex'),
});
const packageRelease = {
  ...stableRelease, assets: [...dshPackages, cliPackage].map(({ filename }) => uploadedAsset(filename)),
};
const desktopRelease = {
  ...stableRelease, assets: [...packageRelease.assets, ...['SHA256SUMS.txt', ...files].map(uploadedAsset)],
};
const partialRelease = { ...desktopRelease, assets: desktopRelease.assets.slice(0, -1) };
const updateChannel = { draft: false, prerelease: true, assets: [{ name: 'latest.yml' }, { name: 'latest-mac.yml' }] };

test('v0.0.9 keeps the four packages and leaves Windows publication and the update channel disabled', async () => {
  const { desktopReleaseState, publishDesktopRelease } = await import(script);
  const tag = 'v0.0.9';
  const calls = [];
  const run = args => {
    calls.push(args);
    return JSON.stringify(args[1].endsWith('/' + tag) ? packageRelease : updateChannel);
  };
  assert.equal(await desktopReleaseState(tag, run), 'disabled');
  assert.deepEqual(calls, [['api', `repos/${repository}/releases/tags/${tag}`]]);
  await assert.rejects(publishDesktopRelease({ repository, tag, run }), /Windows publication is disabled/);
  assert.equal(calls.length, 1);
  await assert.rejects(desktopReleaseState(tag, () => JSON.stringify(stableRelease)), /Missing DSH or CLI/);
  const unexpected = { ...packageRelease, assets: [...packageRelease.assets, uploadedAsset('SHA256SUMS.txt')] };
  await assert.rejects(desktopReleaseState(tag, () => JSON.stringify(unexpected)), /Unexpected Windows assets/);

  const next = 'v0.0.10';
  assert.equal(await desktopReleaseState(next, args =>
    JSON.stringify(args[1].endsWith('/' + next) ? packageRelease : updateChannel)), 'build');
});

test('desktop builds start once and a verified release can be rerun without another build', async (t) => {
  const { desktopReleaseState, prepareWindowsRelease } = await import(script);
  const tag = 'v0.0.4';
  const { feed } = await prepareWindowsRelease({ assetsDir: await fixture(t), repository, tag });
  const state = ({ release = desktopRelease, channel = updateChannel, metadata = feed,
    sums = checksums, builder = contents['latest.yml'] } = {}) => desktopReleaseState(tag, args => {
    if (args[0] === 'api') {
      if (args[1].endsWith('/' + tag)) return JSON.stringify(release);
      if (args[1].endsWith('/desktop-manual-updates')) return channel && JSON.stringify(channel);
    }
    assert.deepEqual(args.slice(0, 2), ['release', 'download']);
    assert.deepEqual(args.slice(-2), ['--output', '-']);
    if (args[2] === 'desktop-manual-updates') return metadata;
    return args.includes('SHA256SUMS.txt') ? sums : builder;
  });
  assert.equal(await state({ release: packageRelease, channel: null }), 'build');
  assert.equal(await state({ release: packageRelease }), 'build');
  assert.equal(await state(), 'published');
  await assert.rejects(state({ release: partialRelease }), /original publish job/);
  await assert.rejects(state({ channel: null }), /original publish job/);
  await assert.rejects(state({ sums: 'wrong' }), /SHA256SUMS/);
  await assert.rejects(state({ metadata: feed.replaceAll('v0.0.4/', 'v0.0.3/') }), /channel mismatch/);
  await assert.rejects(state({ builder: contents['latest.yml'].replace(hash, 'wrong') }), /metadata does not match/);
});

async function publication(t, {
  target = repository, channel = updateChannel, published = packageRelease, afterUpload = desktopRelease,
  remoteChecksums = checksums, previous = 'previous metadata', uploadFailures = 0, failInstallers = false,
} = {}) {
  const { publishDesktopRelease } = await import(script);
  const assetsDir = await fixture(t);
  const calls = [];
  const uploaded = [];
  let failures = uploadFailures;
  const run = async (args) => {
    calls.push(args);
    if (args[0] === 'api') {
      if (args[1] === `repos/${repository}/releases/tags/desktop-manual-updates`) return channel && JSON.stringify(channel);
      if (args[1] === `repos/${repository}/releases/tags/v0.0.4`) return published && JSON.stringify(published);
      throw new Error(`Unexpected API call ${args}`);
    }
    if (args[1] === 'download') {
      const filename = args[args.indexOf('--pattern') + 1];
      if (filename === 'SHA256SUMS.txt') {
        assert.deepEqual(args.slice(-2), ['--output', '-']);
        return remoteChecksums;
      }
      const dir = args[args.indexOf('--dir') + 1];
      await writeFile(path.join(dir, filename), previous);
    }
    if (args[1] === 'upload' && args[2] === 'v0.0.4') {
      if (args[3].endsWith('SHA256SUMS.txt')) {
        assert.equal(await readFile(args[3], 'utf8'), checksums);
      } else {
        if (failInstallers) throw new Error('interrupted installer upload');
        published = afterUpload;
      }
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

test('first publication preserves all four packages and creates a Windows-only update channel', async (t) => {
  const { calls, error } = await publication(t, { target: repository.toLowerCase(), channel: null, published: packageRelease });
  assert.equal(error, undefined);
  const writes = calls.filter((args) => args[0] === 'release' && args[1] !== 'download');
  assert.deepEqual(writes.map((args) => args.slice(1, 3)), [
    ['upload', 'v0.0.4'], ['upload', 'v0.0.4'], ['create', 'desktop-manual-updates'],
  ]);
  assert.equal(path.basename(writes[0][3]), 'SHA256SUMS.txt');
  assert.deepEqual(writes[1].slice(3, writes[1].indexOf('--repo')).map((file) => path.basename(file)), files);
  assert.ok(writes.every((args) => !args.includes('--clobber')));
  assert.deepEqual(writes[2].slice(3, writes[2].indexOf('--repo')).map((file) => path.basename(file)).sort(),
    ['latest.yml']);
  assert.ok(writes[2].includes('--prerelease'));
  assert.ok(writes[2].includes('--latest=false'));
});

test('a failed installer upload leaves the channel untouched and a retry only adds missing files', async (t) => {
  const failed = await publication(t, { failInstallers: true });
  assert.match(failed.error.message, /interrupted installer/);
  assert.equal(failed.calls.some((args) => args[2] === 'desktop-manual-updates'), false);
  const retry = await publication(t, { published: partialRelease });
  assert.equal(retry.error, undefined);
  const upload = retry.calls.find((args) => args[1] === 'upload' && args[2] === 'v0.0.4');
  assert.deepEqual(upload.slice(3, upload.indexOf('--repo')).map((file) => path.basename(file)), [files.at(-1)]);
  assert.equal(upload.includes('--clobber'), false);
});

test('a retry verifies existing Windows files before filling gaps or touching the feed', async (t) => {
  for (const digest of [undefined, 'sha256:' + '0'.repeat(64)]) {
    const assets = partialRelease.assets.map(asset =>
      asset.name === installer ? { ...asset, digest } : asset);
    const { calls, error } = await publication(t, { published: { ...stableRelease, assets } });
    assert.match(error?.message, /SHA-256|SHA256SUMS/);
    assert.ok(!calls.some(args => ['create', 'upload'].includes(args[1])));
  }
});

test('incomplete or mismatched uploads block channel creation and replacement', async (t) => {
  const assets = desktopRelease.assets.map(asset =>
    asset.name === installer + '.blockmap' ? { ...asset, digest: 'sha256:' + '0'.repeat(64) } : asset);
  for (const [channel, afterUpload, reason] of [
    [null, partialRelease, /Missing SHA-256/],
    [updateChannel, { ...stableRelease, assets }, /SHA256SUMS/],
  ]) {
    const { calls, error } = await publication(t, { channel, afterUpload });
    assert.match(error?.message, reason);
    assert.ok(calls.some(args => args[1] === 'upload' && args[2] === 'v0.0.4'));
    assert.ok(!calls.some(args => args[2] === 'desktop-manual-updates'));
  }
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

test('a verification retry keeps the canonical channel from the first publication', async (t) => {
  const first = await publication(t, { target: repository.toLowerCase() });
  assert.ifError(first.error);
  const feed = JSON.parse(first.uploaded[0]);
  assert.equal(feed.path, `https://github.com/${repository}/releases/download/v0.0.4/${installer}`);
  feed.releaseDate = '2026-01-01T00:00:00.000Z';
  const retry = await publication(t, { published: desktopRelease, previous: JSON.stringify(feed) });
  assert.ifError(retry.error);
  assert.ok(!retry.calls.some(args => ['upload', 'create'].includes(args[1])));
  feed.files[0].size++;
  const repair = await publication(t, { published: desktopRelease, previous: JSON.stringify(feed) });
  assert.ifError(repair.error);
  assert.equal(repair.uploaded.length, 1);
});

test('publication retry resumes feed upload without overwriting a verified version release', async (t) => {
  const { calls, error } = await publication(t, { published: desktopRelease });
  assert.equal(error, undefined);
  assert.equal(calls.some((args) => args[1] === 'create'), false);
  const uploads = calls.filter((args) => args[1] === 'upload');
  assert.equal(uploads.length, 1);
  assert.equal(uploads[0][2], 'desktop-manual-updates');
  assert.ok(uploads[0].includes('--clobber'));
  assert.ok(!calls.flat().some(arg => arg.endsWith('latest-mac.yml')));
  assert.equal(path.basename(uploads[0][3]), 'latest.yml');
});

test('unverified or conflicting assets block both installer and feed uploads', async (t) => {
  for (const [published, reason] of [
    [desktopRelease, /checksums differ/],
    [stableRelease, /Missing DSH or CLI/],
    [{ ...stableRelease, assets: packageRelease.assets.slice(0, -1) }, /Missing DSH or CLI/],
    [{ ...stableRelease, assets: packageRelease.assets.slice(1) }, /Missing DSH or CLI/],
    [{ ...stableRelease, assets: [...packageRelease.assets, uploadedAsset('extra.tgz')] }, /Unexpected/],
    [{ ...stableRelease, assets: [...packageRelease.assets, uploadedAsset(installer)] }, /no checksum manifest/],
    [{ ...stableRelease, assets: [{ ...uploadedAsset(cliPackage.filename), size: 0 }] }, /Incomplete release asset/],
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
