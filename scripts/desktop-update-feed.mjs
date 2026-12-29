import { createHash } from 'node:crypto';
import { createReadStream } from 'node:fs';
import { mkdir, readFile, lstat, writeFile, mkdtemp, rm } from 'node:fs/promises';
import { execFileSync } from 'node:child_process';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { cliPackage } from './cli-release-asset.mjs';
import { dshPackages } from './dsh-release-assets.mjs';

export const MANUAL_CHANNEL = 'desktop-manual-updates';
const stableTag = /^v(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)$/;
const repositoryPattern = /^[A-Za-z0-9_-]+\/[A-Za-z0-9_.-]+$/;
const { repository: publicRepository } = JSON.parse(
  await readFile(new URL('../apps/desktop/release-policy.json', import.meta.url), 'utf8'),
);

const packageNames = [...dshPackages, cliPackage].map(({ filename }) => filename);
const manifest = 'SHA256SUMS.txt';
const channelFile = 'latest.yml';

// Local packaging and verification are useful on any version. Only a
// maintainer's X.Y.0 release can publish Windows files or change the feed.
function isDesktopTag(tag) {
  return stableTag.test(tag) && tag.endsWith('.0');
}

function windowsFiles(tag) {
  if (!stableTag.test(tag)) throw new Error('Expected stable vX.Y.Z tag');
  const installer = `AIM-Knowledge-Base-Setup-${tag.slice(1)}-win-x64.exe`;
  return [installer, `${installer}.blockmap`, channelFile];
}

function verifyMetadata(text, version, installer, hash) {
  const lines = text.split(/\r?\n/);
  for (const field of [`version: ${version}`, `path: ${installer}`, `sha512: ${hash}`]) {
    if (!lines.includes(field)) throw new Error(`Windows update metadata does not match ${installer}`);
  }
}

export async function prepareWindowsRelease({ assetsDir, repository, tag }) {
  if (!repositoryPattern.test(repository) || repository.endsWith('/..')) throw new Error('Invalid GitHub repository');
  const files = windowsFiles(tag);
  const [installer] = files;
  const version = tag.slice(1);
  const sha512 = createHash('sha512');
  let checksums = '';
  let size;
  for (const filename of files) {
    const source = path.join(assetsDir, filename);
    const info = await lstat(source);
    if (!info.isFile() || !info.size) throw new Error(`Missing or empty release payload: ${filename}`);
    const sha256 = createHash('sha256');
    for await (const chunk of createReadStream(source)) {
      sha256.update(chunk);
      if (filename === installer) sha512.update(chunk);
    }
    if (filename === installer) size = info.size;
    checksums += `${sha256.digest('hex')}  ${filename}\n`;
  }

  // Compare the builder's top-level fields with the executable before exposing an update.
  const hash = sha512.digest('base64');
  verifyMetadata(await readFile(path.join(assetsDir, channelFile), 'utf8'), version, installer, hash);
  const url = `https://github.com/${repository}/releases/download/${tag}/${installer}`;
  // JSON is valid YAML. Use an absolute URL because the channel has its own tag.
  const feed = JSON.stringify({
    version, files: [{ url, sha512: hash, size }], path: url, sha512: hash,
    releaseDate: new Date().toISOString(), releaseName: `AIM Knowledge Base ${tag}`,
  }, null, 2) + '\n';
  return { files, checksums, feed };
}

function gh(args) {
  try {
    return execFileSync('gh', args, { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] });
  } catch (error) {
    if (args[0] === 'api' && /HTTP 404/.test(String(error.stderr))) return null;
    throw error;
  }
}

// Check before starting the Windows build and again under the publish lock.
async function checkRelease(repository, tag, run) {
  const files = windowsFiles(tag);
  const published = await run(['api', `repos/${repository}/releases/tags/${tag}`]);
  const release = published && JSON.parse(published);
  if (release?.draft !== false || release?.prerelease !== false || !Array.isArray(release.assets)) {
    throw new Error('Desktop uploads require a published stable release');
  }
  if (release.assets.some(asset => asset.state !== 'uploaded' || !(asset.size > 0))) {
    throw new Error('Incomplete release asset found; verify the upload before updating the channel');
  }

  const existing = new Map(release.assets.map(asset => [asset.name, asset]));
  for (const name of packageNames) {
    if (!existing.has(name)) throw new Error(`Missing DSH or CLI release package: ${name}`);
  }
  const allowed = new Set([...packageNames, manifest, ...files]);
  if (existing.size !== release.assets.length || release.assets.some(asset => !allowed.has(asset.name))) {
    throw new Error('Unexpected release assets');
  }
  if (!existing.has(manifest) && existing.size !== packageNames.length) {
    throw new Error('Existing desktop assets have no checksum manifest');
  }
  return existing;
}

async function readChannel(repository, run) {
  const data = await run(['api', `repos/${repository}/releases/tags/${MANUAL_CHANNEL}`]);
  if (data === null) return null;
  const channel = JSON.parse(data);
  if (channel?.prerelease !== true || channel?.draft !== false) {
    throw new Error('Manual channel must be a published prerelease');
  }
  return channel;
}

function matchesChannel(feed, version, url, size, hash) {
  const file = feed?.files?.[0];
  return feed?.version === version && feed.path === url && Array.isArray(feed.files) && feed.files.length === 1 &&
    file?.url === url && file.size === size && !!hash && feed.sha512 === hash && file.sha512 === hash;
}

function verifyWindowsAssets(assets, files, checksums, { partial = false } = {}) {
  const lines = checksums.split('\n');
  if (lines.length !== files.length + 1 || lines.at(-1) !== '') throw new Error('Invalid SHA256SUMS.txt');
  for (const [index, name] of files.entries()) {
    if (partial && !assets.has(name)) continue;
    const digest = assets.get(name)?.digest;
    if (!/^sha256:[a-f0-9]{64}$/.test(digest)) throw new Error(`Missing SHA-256 for ${name}`);
    if (lines[index] !== `${digest.slice(7)}  ${name}`) {
      throw new Error(`Windows release assets differ from SHA256SUMS.txt: ${name}`);
    }
  }
}

// A new build cannot safely replace artifacts from a previous attempt.
export async function desktopReleaseState(tag, run = gh) {
  const assets = await checkRelease(publicRepository, tag, run);
  if (!isDesktopTag(tag)) {
    if (assets.size !== packageNames.length) throw new Error(`Unexpected Windows assets for ${tag}`);
    return 'disabled';
  }
  const channel = await readChannel(publicRepository, run);
  if (!assets.has(manifest)) return 'build';

  const files = windowsFiles(tag);
  if (!files.every(name => assets.has(name)) || !channel) {
    throw new Error('Incomplete Windows release. Retry the original publish job with its build artifacts.');
  }
  const download = (ref, name) => run(['release', 'download', ref, '--repo', publicRepository,
    '--pattern', name, '--output', '-']);
  verifyWindowsAssets(assets, files, await download(tag, manifest));

  const [installer] = files;
  const url = `https://github.com/${publicRepository}/releases/download/${tag}/${installer}`;
  const feed = JSON.parse(await download(MANUAL_CHANNEL, channelFile));
  if (!matchesChannel(feed, tag.slice(1), url, assets.get(installer).size, feed?.sha512)) {
    throw new Error('Windows update channel mismatch. Retry the original publish job.');
  }
  verifyMetadata(await download(tag, channelFile), feed.version, installer, feed.sha512);
  return 'published';
}

async function attachDesktopAssets({ repository, tag, assetsDir, temporary, run }, { files, checksums }) {
  const existing = await checkRelease(repository, tag, run);
  const verify = async (assets, options) => {
    const remote = await run(['release', 'download', tag, '--repo', repository, '--pattern', manifest, '--output', '-']);
    if (remote !== checksums) throw new Error('Published release checksums differ; version assets must not be overwritten');
    verifyWindowsAssets(assets, files, checksums, options);
  };
  // The four packages are independent of the desktop checksum manifest.
  // A retry may only fill gaps from the original Windows build.
  if (existing.has(manifest)) {
    await verify(existing, { partial: true });
  } else {
    const file = path.join(temporary, manifest);
    await writeFile(file, checksums);
    await run(['release', 'upload', tag, file, '--repo', repository]);
  }
  const missing = files.filter(name => !existing.has(name)).map(name => path.join(assetsDir, name));
  if (missing.length) {
    await run(['release', 'upload', tag, ...missing, '--repo', repository]);
    // Only expose the update after GitHub confirms the original build's bytes.
    await verify(await checkRelease(repository, tag, run));
  }
}

export async function publishDesktopRelease({ repository: target, tag, assetsDir, commit = tag, run = gh }) {
  if (typeof target !== 'string' || target.toLowerCase() !== publicRepository.toLowerCase()) {
    throw new Error(`Desktop releases must target ${publicRepository}`);
  }
  if (!isDesktopTag(tag)) throw new Error(`Windows publication is disabled for ${tag}`);
  const repository = publicRepository;
  const payload = await prepareWindowsRelease({ assetsDir, repository, tag });
  const channel = await readChannel(repository, run);
  const temporary = await mkdtemp(path.join(os.tmpdir(), 'aim-publish-feed-'));
  try {
    await attachDesktopAssets({ repository, tag, assetsDir, temporary, run }, payload);
    const feed = path.join(temporary, channelFile);
    await writeFile(feed, payload.feed);
    if (channel === null) {
      await run(['release', 'create', MANUAL_CHANNEL, feed, '--repo', repository, '--target', commit,
        '--prerelease', '--latest=false', '--title', 'AIM Knowledge Base manual update channel',
        '--notes', 'Windows update metadata only. Installers and checksums are in immutable version releases.']);
    } else {
      // Preserve any unrelated historical channel assets. Only latest.yml is mutable.
      const backupDir = path.join(temporary, 'backup');
      const hasPrevious = channel.assets?.some(asset => asset.name === channelFile);
      if (hasPrevious) {
        await mkdir(backupDir);
        await run(['release', 'download', MANUAL_CHANNEL, '--repo', repository, '--pattern', channelFile, '--dir', backupDir]);
        // A retry after a failed post-upload check must preserve an already
        // correct feed, including its original release date.
        const previous = await readFile(path.join(backupDir, channelFile), 'utf8');
        const expected = JSON.parse(payload.feed);
        try {
          if (matchesChannel(JSON.parse(previous), expected.version, expected.path, expected.files[0].size, expected.sha512)) {
            return;
          }
        } catch (error) {
          if (!(error instanceof SyntaxError)) throw error;
          // A legacy YAML feed can still be backed up and replaced below.
        }
      }
      const upload = async (file) => {
        let failure;
        for (let attempt = 0; attempt < 3; attempt++) {
          try { await run(['release', 'upload', MANUAL_CHANNEL, file, '--repo', repository, '--clobber']); return; }
          catch (error) { failure = error; }
        }
        throw failure;
      };
      try {
        await upload(feed);
      } catch (error) {
        // GitHub asset replacement is not atomic. Restore the previous feed if possible.
        if (hasPrevious) {
          try { await upload(path.join(backupDir, channelFile)); }
          catch (recoveryError) { throw new AggregateError([error, recoveryError], 'Manual feed upload and recovery failed'); }
        }
        throw error;
      }
    }
  } finally {
    await rm(temporary, { recursive: true, force: true });
  }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
  const [mode, tag, assetsDir] = process.argv.slice(2);
  if (mode === '--check-release') {
    console.log(await desktopReleaseState(tag));
  } else if (mode === '--verify' && assetsDir) {
    const { checksums } = await prepareWindowsRelease({ repository: publicRepository, tag, assetsDir });
    process.stdout.write(checksums);
  } else if (mode === '--publish' && stableTag.test(tag) && assetsDir) {
    const commit = execFileSync('git', ['rev-parse', `${tag}^{commit}`], { encoding: 'utf8' }).trim();
    await publishDesktopRelease({ repository: process.env.GITHUB_REPOSITORY, tag, assetsDir, commit });
  } else {
    throw new Error('Expected --check-release TAG, --verify TAG DIR or --publish TAG DIR');
  }
}
