import { createHash } from 'node:crypto';
import { createReadStream } from 'node:fs';
import { mkdir, readFile, readdir, stat, writeFile, mkdtemp, rm } from 'node:fs/promises';
import { execFileSync } from 'node:child_process';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { dshPackages } from './dsh-release-assets.mjs';

export const MANUAL_CHANNEL = 'desktop-manual-updates';
const stableTag = /^v(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)$/;
const repositoryPattern = /^[A-Za-z0-9_-]+\/[A-Za-z0-9_.-]+$/;
const { repository: publicRepository } = JSON.parse(
  await readFile(new URL('../apps/desktop/release-policy.json', import.meta.url), 'utf8'),
);

export async function buildManualFeed({ assetsDir, repository, tag }) {
  if (!repositoryPattern.test(repository) || repository.endsWith('/..')) throw new Error('Invalid GitHub repository');
  if (!stableTag.test(tag)) throw new Error('Expected stable vX.Y.Z tag');
  const version = tag.slice(1);
  const describe = async (filename) => {
    const filenamePath = path.join(assetsDir, filename);
    const info = await stat(filenamePath);
    if (!info.isFile() || info.size === 0) throw new Error(`Missing or empty release payload: ${filename}`);
    const hash = createHash('sha512');
    for await (const chunk of createReadStream(filenamePath)) hash.update(chunk);
    return {
      url: `https://github.com/${repository}/releases/download/${tag}/${encodeURIComponent(filename)}`,
      sha512: hash.digest('base64'), size: info.size,
    };
  };
  const platforms = {
    'latest-mac.yml': [`SAG-${version}-mac-arm64.zip`, `SAG-${version}-mac-arm64.dmg`],
    'latest.yml': [`AIM-Knowledge-Base-Setup-${version}-win-x64.exe`],
  };
  const result = {};
  for (const [name, filenames] of Object.entries(platforms)) {
    const files = await Promise.all(filenames.map(describe));
    // JSON is valid YAML; electron-updater parses these documents with js-yaml.
    result[name] = JSON.stringify({ version, files, path: files[0].url, sha512: files[0].sha512,
      releaseDate: new Date().toISOString(), releaseName: `AIM Knowledge Base ${tag}` }, null, 2) + '\n';
  }
  return result;
}

function gh(args) {
  try {
    return execFileSync('gh', args, { encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe'] });
  } catch (error) {
    if (args[0] === 'api' && /HTTP 404/.test(String(error.stderr))) return null;
    throw error;
  }
}

async function attachDesktopAssets({ repository, tag, assetsDir, temporary, run }) {
  const published = await run(['api', `repos/${repository}/releases/tags/${tag}`]);
  const release = published && JSON.parse(published);
  if (release?.draft !== false || release?.prerelease !== false || !Array.isArray(release.assets)) {
    throw new Error('Desktop uploads require a published stable release');
  }
  if (release.assets.some((asset) => asset.state !== 'uploaded')) {
    throw new Error('Incomplete release asset found; verify the upload before updating the channel');
  }

  const manifest = 'SHA256SUMS.txt';
  const existing = new Set(release.assets.map((asset) => asset.name));
  const upload = (names) => run(['release', 'upload', tag,
    ...names.map((name) => path.join(assetsDir, name)), '--repo', repository]);
  // DSH packages ship with the tag and are outside the desktop checksum manifest.
  const onlyDsh = existing.size === dshPackages.length && dshPackages.every(({ filename }) => existing.has(filename));
  if (existing.size === 0 || onlyDsh) {
    // Record the build first. A retry may only fill gaps from the same build.
    await upload([manifest]);
  } else {
    if (!existing.has(manifest)) throw new Error('Existing release assets have no checksum manifest');
    await run(['release', 'download', tag, '--repo', repository, '--pattern', manifest, '--dir', temporary]);
    const remote = await readFile(path.join(temporary, manifest), 'utf8');
    const local = await readFile(path.join(assetsDir, manifest), 'utf8');
    if (remote !== local) throw new Error('Published release checksums differ; version assets must not be overwritten');
  }
  const missing = (await readdir(assetsDir)).filter((name) => name !== manifest && !existing.has(name));
  if (missing.length) await upload(missing.sort());
}

export async function publishDesktopRelease({ repository, tag, assetsDir, commit = tag, run = gh }) {
  if (typeof repository !== 'string' || repository.toLowerCase() !== publicRepository.toLowerCase()) {
    throw new Error(`Desktop releases must target ${publicRepository}`);
  }
  const feed = await buildManualFeed({ assetsDir, repository, tag });
  const channelJson = await run(['api', `repos/${repository}/releases/tags/${MANUAL_CHANNEL}`]);
  const channel = channelJson === null ? null : JSON.parse(channelJson);
  if (channelJson !== null && (channel?.prerelease !== true || channel?.draft !== false)) {
    throw new Error('Manual channel must be a published prerelease');
  }
  const temporary = await mkdtemp(path.join(os.tmpdir(), 'aim-publish-feed-'));
  try {
    await attachDesktopAssets({ repository, tag, assetsDir, temporary, run });
    const feedDir = path.join(temporary, 'feed');
    await mkdir(feedDir);
    for (const [name, content] of Object.entries(feed)) await writeFile(path.join(feedDir, name), content);
    const feedFiles = Object.keys(feed).map((name) => path.join(feedDir, name));
    if (channel === null) {
      // This non-version prerelease is an intentionally mutable index, never an installer release.
      await run(['release', 'create', MANUAL_CHANNEL, ...feedFiles, '--repo', repository, '--target', commit,
        '--prerelease', '--latest=false', '--title', 'AIM Knowledge Base manual update channel',
        '--notes', 'Update metadata only. Installers and checksums are in immutable version releases.']);
    } else {
      const backupDir = path.join(temporary, 'backup');
      await mkdir(backupDir);
      const backupFiles = [];
      for (const name of Object.keys(feed)) {
        if (channel.assets?.some((asset) => asset.name === name)) {
          await run(['release', 'download', MANUAL_CHANNEL, '--repo', repository, '--pattern', name, '--dir', backupDir]);
          backupFiles.push(path.join(backupDir, name));
        }
      }
      const upload = async (files) => {
        let failure;
        for (let attempt = 0; attempt < 3; attempt++) {
          try {
            await run(['release', 'upload', MANUAL_CHANNEL, ...files, '--repo', repository, '--clobber']);
            return;
          } catch (error) { failure = error; }
        }
        throw failure;
      };
      try {
        await upload(feedFiles);
      } catch (error) {
        // GitHub asset replacement is not atomic: restore the previous metadata
        // when possible, but retain failure so CI requires operator attention.
        if (backupFiles.length) {
          try { await upload(backupFiles); }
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
  const [tag, assetsDir = 'release-assets'] = process.argv.slice(2);
  const commit = execFileSync('git', ['rev-parse', `${tag}^{commit}`], { encoding: 'utf8' }).trim();
  await publishDesktopRelease({ repository: process.env.GITHUB_REPOSITORY, tag, assetsDir, commit });
}
