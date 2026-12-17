import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdtemp, writeFile, rm, readFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { spawnSync } from 'node:child_process';
import test from 'node:test';

const root = new URL('../../', import.meta.url);
const script = new URL('../desktop-update-feed.mjs', import.meta.url);
const repository = 'boyanilu/AIM-Knowledge-Base';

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
  for (const filename of ['SAG-0.0.4-mac-arm64.zip', 'SAG-0.0.4-mac-arm64.dmg', 'SAG-Setup-0.0.4-win-x64.exe']) {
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
  await writeFile(path.join(dir, 'SAG-Setup-0.0.4-win-x64.exe'), '');
  await assert.rejects(buildManualFeed({ assetsDir: dir, repository, tag: 'v0.0.4' }), /empty release payload/);
});

const stableRelease = { draft: false, prerelease: false };
const updateChannel = { draft: false, prerelease: true, assets: [{ name: 'latest.yml' }, { name: 'latest-mac.yml' }] };

async function publication(t, {
  target = repository, channel = updateChannel, published = null,
  remoteChecksums = 'test checksums\n', uploadFailures = 0,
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
    if (args[1] === 'upload') {
      uploaded.push(await readFile(args[3], 'utf8'));
      if (failures-- > 0) throw new Error('simulated interrupted upload');
    }
    return '';
  };
  let error;
  try { await publishDesktopRelease({ repository: target, tag: 'v0.0.4', assetsDir, notesFile: 'notes.md', run }); }
  catch (value) { error = value; }
  return { calls, error, uploaded };
}

test('publication rejects another repository before calling GitHub', async (t) => {
  const { calls, error } = await publication(t, { target: 'Zleap-AI/SAG' });
  assert.match(error.message, /must target boyanilu\/AIM-Knowledge-Base/);
  assert.equal(calls.length, 0);
});

test('first desktop release becomes latest and seeds a separate prerelease index', async (t) => {
  const { calls, error } = await publication(t, { target: repository.toLowerCase(), channel: null });
  assert.equal(error, undefined);
  const creates = calls.filter((args) => args[1] === 'create');
  assert.equal(creates.length, 2);
  assert.equal(creates[0][2], 'v0.0.4');
  assert.ok(creates[0].includes('AIM Knowledge Base v0.0.4'));
  assert.ok(creates[0].includes('--verify-tag'));
  assert.ok(creates[0].includes('--latest=true'));
  assert.equal(creates[1][2], 'desktop-manual-updates');
  assert.deepEqual(creates[1].slice(3, creates[1].indexOf('--repo')).map((file) => path.basename(file)).sort(),
    ['latest-mac.yml', 'latest.yml']);
  assert.ok(creates[1].includes('--prerelease'));
  assert.ok(creates[1].includes('--latest=false'));
});

test('subsequent releases become latest and refresh only the existing index', async (t) => {
  const { calls, error } = await publication(t);
  assert.equal(error, undefined);
  const creates = calls.filter((args) => args[1] === 'create');
  assert.equal(creates.length, 1);
  assert.ok(creates[0].includes('--latest=true'));
  const upload = calls.find((args) => args[1] === 'upload');
  assert.equal(upload[2], 'desktop-manual-updates');
  assert.deepEqual(upload.slice(3, upload.indexOf('--repo')).map((file) => path.basename(file)).sort(),
    ['latest-mac.yml', 'latest.yml']);
});

test('invalid channel or existing release status blocks publication', async (t) => {
  for (const options of [
    { channel: stableRelease }, { channel: { ...updateChannel, draft: true } },
    { published: updateChannel }, { published: { ...stableRelease, draft: true } },
  ]) {
    const { calls, error } = await publication(t, options);
    assert.match(error.message, options.channel ? /published prerelease/ : /published stable release/);
    assert.equal(calls.some((args) => ['create', 'upload', 'edit'].includes(args[1])), false);
  }
});

test('publication retry resumes feed upload without overwriting a verified version release', async (t) => {
  const { calls, error } = await publication(t, { published: stableRelease });
  assert.equal(error, undefined);
  assert.equal(calls.some((args) => args[1] === 'create'), false);
  assert.ok(calls.some((args) => args[1] === 'upload'));
});

test('publication retry rejects changed checksums before updating the feed', async (t) => {
  const { calls, error } = await publication(t, { published: stableRelease, remoteChecksums: 'different artifacts' });
  assert.match(error.message, /checksums differ/);
  assert.equal(calls.some((args) => ['create', 'upload', 'edit'].includes(args[1])), false);
});

test('transient metadata upload failure is retried', async (t) => {
  const { calls, error } = await publication(t, { uploadFailures: 1 });
  assert.equal(error, undefined);
  assert.equal(calls.filter((args) => args[1] === 'upload').length, 2);
});

test('exhausted metadata upload restores previous files and reports the failed publication', async (t) => {
  const { error, uploaded } = await publication(t, { uploadFailures: 3 });
  assert.ok(error);
  assert.equal(uploaded.length, 4);
  assert.equal(uploaded.at(-1), 'previous metadata');
});
