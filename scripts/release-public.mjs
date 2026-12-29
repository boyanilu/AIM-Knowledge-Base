#!/usr/bin/env node

import { spawnSync } from "node:child_process";
import { readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import process from "node:process";
import { createInterface } from "node:readline/promises";
import { fileURLToPath } from "node:url";

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const publicRemote = "origin";
const { repository: publicRepository } = readJson("apps/desktop/release-policy.json");
const releaseBranch = "main";
const releaseTagger = Object.freeze({
  name: "AIM Knowledge Base Release",
  email: "boyanilu@users.noreply.github.com",
});
const unsupportedTargetOverrides = [
  "SAG_PUBLIC_REMOTE",
  "SAG_PUBLIC_REPOSITORY",
  "SAG_RELEASE_BRANCH",
  "SAG_PUBLIC_ALLOW_LOCAL_REMOTE",
];
const releaseFiles = [
  "CHANGELOG.md",
  "README.md",
  "README-CN.md",
  "apps/api/sag_api/__init__.py",
  "apps/desktop/package.json",
  "apps/desktop/package-lock.json",
  "apps/web/package.json",
  "apps/web/package-lock.json",
];

function fail(message) {
  console.error(`release: ${message}`);
  process.exit(1);
}

function run(command, args, {
  capture = false,
  allowFailure = false,
  env = process.env,
} = {}) {
  const result = spawnSync(command, args, {
    cwd: repoRoot,
    encoding: "utf8",
    env,
    stdio: capture ? ["ignore", "pipe", "pipe"] : "inherit",
  });
  if (result.error) fail(`${command} failed: ${result.error.message}`);
  if (result.status !== 0 && !allowFailure) {
    const detail = capture ? result.stderr.trim() : "";
    fail(`${command} ${args.join(" ")} failed${detail ? `: ${detail}` : ""}`);
  }
  return result;
}

function git(args, options) {
  return run("git", args, options);
}

function gitOutput(args) {
  return git(args, { capture: true }).stdout.trim();
}

function gitLines(args) {
  const output = gitOutput(args);
  return output ? output.split(/\r?\n/).filter(Boolean) : [];
}

const stableVersion = /^(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)$/;

function normalizeVersion(value) {
  const version = String(value || "").replace(/^v/, "");
  if (!stableVersion.test(version)) {
    fail(`expected a stable semantic version (X.Y.Z), received ${value || "nothing"}`);
  }
  return version;
}

function compareVersions(left, right) {
  const a = left.split(".").map(BigInt);
  const b = right.split(".").map(BigInt);
  for (let index = 0; index < 3; index += 1) {
    if (a[index] !== b[index]) return a[index] < b[index] ? -1 : 1;
  }
  return 0;
}

function nextPatch(version) {
  const [major, minor, patch] = normalizeVersion(version).split(".");
  return `${major}.${minor}.${BigInt(patch) + 1n}`;
}

function checkPatchStep(current, version) {
  if (!version.endsWith(".0") && version !== nextPatch(current)) {
    fail(`expected next patch ${nextPatch(current)} or a maintainer-selected X.Y.0 release`);
  }
}

function readText(relativePath) {
  return readFileSync(path.join(repoRoot, relativePath), "utf8");
}

function writeText(relativePath, value) {
  writeFileSync(path.join(repoRoot, relativePath), value, "utf8");
}

function readJson(relativePath) {
  return JSON.parse(readText(relativePath));
}

function writeJson(relativePath, value) {
  writeText(relativePath, `${JSON.stringify(value, null, 2)}\n`);
}

function assertJsonVersion(relativePath, version, { lockfile = false } = {}) {
  const value = readJson(relativePath);
  if (value.version !== version) {
    fail(`${relativePath} has version ${value.version || "<missing>"}, expected ${version}`);
  }
  if (lockfile && value.packages?.[""]?.version !== version) {
    fail(`${relativePath} root package has version ${value.packages?.[""]?.version || "<missing>"}, expected ${version}`);
  }
}

function apiVersion() {
  const match = /^__version__ = "(\d+\.\d+\.\d+)"$/m.exec(
    readText("apps/api/sag_api/__init__.py"),
  );
  if (!match) fail("apps/api/sag_api/__init__.py has no stable __version__");
  return match[1];
}

function versionBadge(version) {
  return `https://img.shields.io/badge/AIM-v${version}-18181b`;
}

function assertReleaseMetadata(version) {
  assertJsonVersion("apps/desktop/package.json", version);
  assertJsonVersion("apps/desktop/package-lock.json", version, { lockfile: true });
  assertJsonVersion("apps/web/package.json", version);
  assertJsonVersion("apps/web/package-lock.json", version, { lockfile: true });
  const backendVersion = apiVersion();
  if (backendVersion !== version) {
    fail(`apps/api/sag_api/__init__.py has version ${backendVersion}, expected ${version}`);
  }

  for (const readme of ["README.md", "README-CN.md"]) {
    const contents = readText(readme);
    if (!contents.includes(`src="${versionBadge(version)}"`)
      || !contents.includes(`href="https://github.com/${publicRepository}/releases"`)) {
      fail(`${readme} must link the AIM v${version} badge to ${publicRepository} releases`);
    }
  }

  changelogNotes(readText("CHANGELOG.md"), version);
}

function changelogNotes(changelog, version) {
  const title = `## [${version}]`;
  const sections = changelog.split(/(?=^## )/m).filter((section) => section.startsWith(title));
  if (sections.length !== 1) fail(`CHANGELOG.md must contain exactly one ${title} section`);
  const [heading, ...body] = sections[0].split(/\r?\n/);
  const suffix = heading.slice(title.length);
  if (version === "Unreleased" ? suffix !== "" : !/^ - \d{4}-\d{2}-\d{2}$/.test(suffix)) {
    fail(`CHANGELOG.md has an invalid heading for ${title}`);
  }
  const notes = body.join("\n").trim();
  if (!notes) fail(`CHANGELOG.md ${title} section is empty`);
  return `${notes}\n`;
}

// The installed Windows version can lag several stable source releases.
function publishedNotes(version, desktop) {
  const changelog = readText("CHANGELOG.md");
  const changes = changelogNotes(changelog, version);
  const repo = `https://github.com/${publicRepository}`;
  if (compareVersions(desktop, version) > 0) fail("desktop version is ahead of the release");
  if (!version.endsWith(".0")) {
    if (desktop === version) fail("a patch cannot be its own desktop baseline");
    return `## Windows\n\nThis patch has no installer. [Windows desktop v${desktop}](${repo}/releases/tag/v${desktop}) remains available.\n\n## Changes\n\n${changes}`;
  }
  const sections = [`## Changes\n\n${changes}`];
  if (desktop !== version) {
    const versions = [...changelog.matchAll(/^## \[(\d+\.\d+\.\d+)\] - /gm)].map(match => match[1]);
    const from = versions.indexOf(desktop);
    const to = versions.indexOf(version);
    if (from <= to || to < 0) fail(`missing or out-of-order desktop baseline v${desktop}`);
    sections.push(`## Windows updates since [v${desktop}](${repo}/compare/v${desktop}...v${version})\n`);
    // Keep historical upgrade instructions separate from the current release.
    for (const patch of versions.slice(to + 1, from)) {
      sections.push(`<details>\n<summary>v${patch} release notes</summary>\n\n${changelogNotes(changelog, patch)}\n</details>\n`);
    }
    if (from === to + 1) sections.push("All changes are listed above.\n");
  }
  return sections.join("\n");
}

function bumpJsonVersion(relativePath, version, { lockfile = false } = {}) {
  const value = readJson(relativePath);
  value.version = version;
  if (lockfile) {
    if (!value.packages?.[""]) fail(`${relativePath} has no root package entry`);
    value.packages[""].version = version;
  }
  writeJson(relativePath, value);
}

function bumpApiVersion(currentVersion, nextVersion) {
  const relativePath = "apps/api/sag_api/__init__.py";
  const current = `__version__ = "${currentVersion}"`;
  const contents = readText(relativePath);
  if (!contents.includes(current)) fail(`${relativePath} does not contain ${current}`);
  writeText(relativePath, contents.replace(current, `__version__ = "${nextVersion}"`));
}

function replaceVersionBadge(relativePath, currentVersion, nextVersion) {
  const contents = readText(relativePath);
  writeText(relativePath, contents.replaceAll(versionBadge(currentVersion), versionBadge(nextVersion)));
}

function prepareChangelog(version) {
  const changelog = readText("CHANGELOG.md");
  if (changelog.split(/\r?\n/).some((line) => line.startsWith(`## [${version}]`))) {
    fail(`CHANGELOG.md already contains v${version}`);
  }
  changelogNotes(changelog, "Unreleased");
  const date = new Date().toISOString().slice(0, 10);
  return changelog.replace(/^## \[Unreleased\]$/m, `$&\n\n## [${version}] - ${date}`);
}

function resolveGitHubSshAlias(host) {
  const result = run("ssh", ["-G", host], { capture: true, allowFailure: true });
  if (result.status !== 0) return null;
  const settings = new Map(
    result.stdout
      .split(/\r?\n/)
      .map((line) => line.trim().split(/\s+/, 2))
      .filter(([key, value]) => key && value),
  );
  if (settings.get("hostname")?.toLowerCase() !== "github.com"
    || settings.get("user") !== "git"
    || settings.get("identitiesonly") !== "yes") {
    return null;
  }
  return "github.com";
}

function remoteMatchesRepository(remoteUrl) {
  const normalized = remoteUrl.trim().replace(/\/$/, "").replace(/\.git$/, "");
  if (process.env.SAG_RELEASE_TEST_MODE === "1"
    && (path.isAbsolute(normalized) || normalized.startsWith("file://"))) {
    return normalized.replaceAll("\\", "/").toLowerCase().endsWith(`/${publicRepository.toLowerCase()}`);
  }

  const scp = /^(?:[^@/]+@)?([^:/]+):(.+)$/.exec(normalized);
  if (scp && !normalized.includes("://")) {
    const host = scp[1].toLowerCase();
    const effectiveHost = host === "github.com" ? host : resolveGitHubSshAlias(host);
    return effectiveHost === "github.com"
      && scp[2].replace(/^\//, "").toLowerCase() === publicRepository.toLowerCase();
  }
  try {
    const parsed = new URL(normalized);
    const host = parsed.hostname.toLowerCase();
    const effectiveHost = parsed.protocol === "ssh:" && host !== "github.com"
      ? resolveGitHubSshAlias(host)
      : host;
    return ["https:", "ssh:"].includes(parsed.protocol)
      && effectiveHost === "github.com"
      && parsed.pathname.replace(/^\//, "").toLowerCase() === publicRepository.toLowerCase();
  } catch {
    return false;
  }
}

function assertPublicRemote() {
  const overrides = unsupportedTargetOverrides.filter((name) => process.env[name]);
  if (overrides.length) {
    fail(
      `release target is fixed at ${publicRemote} ${publicRepository} ${releaseBranch}; remove unsupported environment overrides: ${overrides.join(", ")}`,
    );
  }

  const fetchUrls = gitLines(["remote", "get-url", "--all", publicRemote]);
  const pushUrls = gitLines(["remote", "get-url", "--push", "--all", publicRemote]);
  if (fetchUrls.length !== 1) {
    fail(`${publicRemote} must have exactly one fetch URL; found ${fetchUrls.length}`);
  }
  if (pushUrls.length !== 1) {
    fail(`${publicRemote} must have exactly one push URL; found ${pushUrls.length}`);
  }
  const [fetchUrl] = fetchUrls;
  const [pushUrl] = pushUrls;
  for (const [kind, remoteUrl] of [["fetch", fetchUrl], ["push", pushUrl]]) {
    if (!remoteMatchesRepository(remoteUrl)) {
      fail(`${publicRemote} ${kind} URL points to ${remoteUrl}; expected ${publicRepository}`);
    }
  }
  return fetchUrl;
}

function assertPublicHistory(remoteBranchRef) {
  if (git(["merge-base", "--is-ancestor", remoteBranchRef, "HEAD"], { allowFailure: true }).status !== 0) {
    fail(`local ${releaseBranch} does not contain ${publicRemote}/${releaseBranch}; reconcile before releasing`);
  }
  const localRoots = gitLines(["rev-list", "--max-parents=0", "HEAD"]).sort();
  const remoteRoots = gitLines(["rev-list", "--max-parents=0", remoteBranchRef]).sort();
  if (localRoots.join("\n") !== remoteRoots.join("\n")) {
    fail("local history contains roots outside the public repository; release from an independent public clone");
  }
}

function assertCommitContainedInPublicHistory(commit, remoteBranchRef) {
  if (git(["merge-base", "--is-ancestor", commit, remoteBranchRef], { allowFailure: true }).status !== 0) {
    fail(`${commit} is not contained in ${publicRemote}/${releaseBranch}`);
  }
  const commitRoots = gitLines(["rev-list", "--max-parents=0", commit]).sort();
  const remoteRoots = gitLines(["rev-list", "--max-parents=0", remoteBranchRef]).sort();
  if (commitRoots.join("\n") !== remoteRoots.join("\n")) {
    fail(`${commit} contains roots outside the public repository`);
  }
}

function assertHeadExactlyMatches(remoteBranchRef, action) {
  const headCommit = gitOutput(["rev-parse", "HEAD^{commit}"]);
  const remoteCommit = gitOutput(["rev-parse", `${remoteBranchRef}^{commit}`]);
  if (headCommit !== remoteCommit) {
    fail(
      `local HEAD ${headCommit} must exactly match ${publicRemote}/${releaseBranch} ${remoteCommit} before ${action}`,
    );
  }
  return remoteCommit;
}

function localTagExists(tag) {
  return git(["show-ref", "--verify", "--quiet", `refs/tags/${tag}`], { allowFailure: true }).status === 0;
}

function remoteTagExists(tag) {
  return Boolean(gitOutput(["ls-remote", "--tags", publicRemote, `refs/tags/${tag}`]));
}

function releaseTagEnvironment() {
  return {
    ...process.env,
    GIT_AUTHOR_NAME: releaseTagger.name,
    GIT_AUTHOR_EMAIL: releaseTagger.email,
    GIT_COMMITTER_NAME: releaseTagger.name,
    GIT_COMMITTER_EMAIL: releaseTagger.email,
  };
}

function assertLocalAnnotatedTag(tag, expectedCommit) {
  if (gitOutput(["cat-file", "-t", tag]) !== "tag") {
    fail(`local ${tag} must be an annotated tag`);
  }
  const tagCommit = gitOutput(["rev-parse", `${tag}^{commit}`]);
  if (tagCommit !== expectedCommit) {
    fail(`local ${tag} points to ${tagCommit}, expected public main ${expectedCommit}`);
  }
  const [taggerName, rawTaggerEmail = ""] = gitOutput([
    "for-each-ref",
    "--format=%(taggername)%00%(taggeremail)",
    `refs/tags/${tag}`,
  ]).split("\0");
  const taggerEmail = rawTaggerEmail.replace(/^<|>$/g, "");
  if (taggerName !== releaseTagger.name || taggerEmail !== releaseTagger.email) {
    fail(
      `local ${tag} tagger must be ${releaseTagger.name} <${releaseTagger.email}>`,
    );
  }
}

function ensureLocalAnnotatedTag(tag, expectedCommit) {
  if (localTagExists(tag)) {
    assertLocalAnnotatedTag(tag, expectedCommit);
    return;
  }
  git(["tag", "-a", tag, expectedCommit, "-m", `AIM Knowledge Base ${tag}`], {
    env: releaseTagEnvironment(),
  });
  assertLocalAnnotatedTag(tag, expectedCommit);
}

function fetchPublicState() {
  const remoteUrl = assertPublicRemote();
  const remoteBranchRef = `refs/remotes/${publicRemote}/${releaseBranch}`;
  git([
    "fetch",
    "--prune",
    "--force",
    "--no-tags",
    publicRemote,
    `+refs/heads/${releaseBranch}:${remoteBranchRef}`,
  ]);
  if (git(["show-ref", "--verify", "--quiet", remoteBranchRef], { allowFailure: true }).status !== 0) {
    fail(`missing ${publicRemote}/${releaseBranch} after fetch`);
  }
  return { remoteUrl, remoteBranchRef };
}

function remoteStableTags() {
  const output = gitOutput([
    "ls-remote",
    "--tags",
    "--refs",
    publicRemote,
    "refs/tags/v*.*.*",
  ]);
  const tags = output
    ? output
      .split(/\r?\n/)
      .map((line) => line.split(/\s+/)[1]?.replace(/^refs\/tags\//, ""))
      .filter((tag) => tag?.startsWith("v") && stableVersion.test(tag.slice(1)))
    : [];
  return [...new Set(tags)]
    .sort((left, right) => compareVersions(normalizeVersion(right), normalizeVersion(left)));
}

function highestStableTag() {
  return remoteStableTags()[0] || null;
}

async function confirmAction(tag, remoteUrl, action, assumeYes) {
  if (assumeYes) return;
  if (process.env.SAG_RELEASE_TEST_MODE !== "1"
    && (!process.stdin.isTTY || !process.stdout.isTTY)) {
    fail("interactive confirmation is unavailable; pass --yes to confirm explicitly");
  }
  console.log(`\nRelease plan:`);
  console.log(`  source: ${gitOutput(["branch", "--show-current"])} at ${gitOutput(["rev-parse", "--short", "HEAD"])}`);
  console.log(`  target: ${publicRemote} (${remoteUrl})`);
  console.log(`  tag:    ${tag}`);
  console.log(`  action: ${action}`);
  const prompt = createInterface({ input: process.stdin, output: process.stdout });
  const answer = await prompt.question(`\nType ${tag} to continue: `);
  prompt.close();
  if (answer.trim() !== tag) fail("release cancelled");
}

function assertPreparedVersion(version) {
  assertReleaseMetadata(version);
  const latestPublicTag = highestStableTag();
  if (latestPublicTag && compareVersions(version, normalizeVersion(latestPublicTag)) <= 0) {
    fail(`prepared version ${version} must be greater than latest public tag ${latestPublicTag}`);
  }
  if (latestPublicTag) checkPatchStep(latestPublicTag, version);
}

function writeReleaseFiles(currentVersion, version, changelog) {
  bumpJsonVersion("apps/desktop/package.json", version);
  bumpJsonVersion("apps/desktop/package-lock.json", version, { lockfile: true });
  bumpJsonVersion("apps/web/package.json", version);
  bumpJsonVersion("apps/web/package-lock.json", version, { lockfile: true });
  bumpApiVersion(currentVersion, version);
  replaceVersionBadge("README.md", currentVersion, version);
  replaceVersionBadge("README-CN.md", currentVersion, version);
  writeText("CHANGELOG.md", changelog);
  assertReleaseMetadata(version);
}

function assertCleanAttachedHead({ requireReleaseBranch = false } = {}) {
  const status = gitOutput(["status", "--porcelain=v1", "--untracked-files=all"]);
  if (status) fail("working tree must be clean for remote release operations");
  const branch = gitOutput(["branch", "--show-current"]);
  if (!branch) fail("release operations require an attached branch, not detached HEAD");
  if (requireReleaseBranch && branch !== releaseBranch) {
    fail(`release from ${releaseBranch}, not ${branch}`);
  }
  return branch;
}

function validatePreparedTagState(version, tag, expectedRemoteCommit = null) {
  assertCleanAttachedHead({ requireReleaseBranch: true });
  const { remoteUrl, remoteBranchRef } = fetchPublicState();
  const remoteCommit = assertHeadExactlyMatches(remoteBranchRef, "publishing a release tag");
  if (expectedRemoteCommit && remoteCommit !== expectedRemoteCommit) {
    fail(
      `${publicRemote}/${releaseBranch} changed after confirmation: expected ${expectedRemoteCommit}, found ${remoteCommit}`,
    );
  }
  assertPublicHistory(remoteBranchRef);
  if (remoteTagExists(tag)) fail(`tag ${tag} already exists on ${publicRemote}`);
  assertPreparedVersion(version);
  if (localTagExists(tag)) assertLocalAnnotatedTag(tag, remoteCommit);
  return { remoteUrl, remoteCommit };
}

async function prepareReleaseMetadata(rawVersion, flags) {
  const version = normalizeVersion(rawVersion);
  const tag = `v${version}`;
  const dryRun = flags.has("--dry-run");
  const currentVersion = normalizeVersion(apiVersion());
  if (localTagExists(tag)) fail(`tag ${tag} already exists locally`);
  if (compareVersions(version, currentVersion) <= 0) {
    fail(`new version ${version} must be greater than current version ${currentVersion}`);
  }
  checkPatchStep(currentVersion, version);

  assertReleaseMetadata(currentVersion);
  const changelog = prepareChangelog(version);
  if (dryRun) {
    console.log(`release: local preparation preflight passed; v${currentVersion} can advance to ${tag}`);
    return;
  }

  writeReleaseFiles(currentVersion, version, changelog);
  git(["diff", "--check", "--", ...releaseFiles]);
  git(["diff", "--stat", "--", ...releaseFiles]);
  console.log(
    `release: prepared local metadata for ${tag}; no files were staged or committed, and no remote or tag was touched`,
  );
}

async function publishPreparedTag(rawVersion, flags) {
  const version = normalizeVersion(rawVersion);
  const tag = `v${version}`;
  const dryRun = flags.has("--dry-run");
  const assumeYes = flags.has("--yes");

  const { remoteUrl, remoteCommit } = validatePreparedTagState(version, tag);

  if (dryRun) {
    console.log(`release: tag-only preflight passed; ${tag} will point exactly to ${publicRemote}/${releaseBranch} at ${remoteCommit}`);
    return;
  }

  await confirmAction(
    tag,
    remoteUrl,
    `create an annotated tag at exact ${publicRemote}/${releaseBranch} ${remoteCommit} and push the tag only`,
    assumeYes,
  );
  const finalState = validatePreparedTagState(version, tag, remoteCommit);
  ensureLocalAnnotatedTag(tag, finalState.remoteCommit);
  git([
    "push",
    publicRemote,
    `refs/tags/${tag}:refs/tags/${tag}`,
  ]);
  console.log(`release: pushed ${tag}. Start the base release with gh workflow run release.yml --repo ${publicRepository} --ref ${tag}`);
}

function verifyLatestRelease(rawTag, expectedSha) {
  const version = normalizeVersion(rawTag);
  const tag = `v${version}`;
  if (rawTag !== tag) fail(`expected canonical tag ${tag}, received ${rawTag || "nothing"}`);
  if (!/^[0-9a-f]{40,64}$/i.test(String(expectedSha || ""))) {
    fail(`expected a Git commit SHA, received ${expectedSha || "nothing"}`);
  }

  const { remoteBranchRef } = fetchPublicState();
  git(["fetch", "--force", publicRemote, `+refs/tags/${tag}:refs/tags/${tag}`]);

  const tagCommit = gitOutput(["rev-parse", `${tag}^{commit}`]);
  const expectedCommit = gitOutput(["rev-parse", `${expectedSha}^{commit}`]);
  assertLocalAnnotatedTag(tag, expectedCommit);
  assertCommitContainedInPublicHistory(tagCommit, remoteBranchRef);
  const latestPublicTag = highestStableTag();
  if (latestPublicTag !== tag) {
    fail(`${tag} is no longer the newest stable tag on ${publicRemote}/${releaseBranch}; found ${latestPublicTag || "none"}`);
  }
  console.log(`release: ${tag} is immutable, on public main, and newest`);
}

const args = process.argv.slice(2);
if (args[0] === "--next-patch") {
  console.log(nextPatch(args[1] ?? apiVersion()));
} else if (args[0] === "--published-notes") {
  process.stdout.write(publishedNotes(normalizeVersion(args[1]), normalizeVersion(args[2])));
} else if (args[0] === "--verify") {
  const version = normalizeVersion(args[1]);
  assertReleaseMetadata(version);
  console.log(`release: metadata verified for v${version}`);
} else if (args[0] === "--notes") {
  process.stdout.write(changelogNotes(readText("CHANGELOG.md"), normalizeVersion(args[1])));
} else if (args[0] === "--verify-latest") {
  verifyLatestRelease(args[1], args[2]);
} else if (args[0] === "--prepare") {
  const flags = new Set(args.slice(2));
  const supportedFlags = new Set(["--dry-run"]);
  for (const flag of flags) {
    if (!supportedFlags.has(flag)) fail(`unknown --prepare flag ${flag}`);
  }
  await prepareReleaseMetadata(args[1], flags);
} else if (args[0] === "--tag-only") {
  const flags = new Set(args.slice(2));
  const supportedFlags = new Set(["--dry-run", "--yes"]);
  for (const flag of flags) {
    if (!supportedFlags.has(flag)) fail(`unknown --tag-only flag ${flag}`);
  }
  await publishPreparedTag(args[1], flags);
} else {
  fail(
    "positional release mode and --no-push were removed; use --prepare VERSION in a reviewed public PR, then --tag-only VERSION after merge",
  );
}
