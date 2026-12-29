import assert from "node:assert/strict";
import { spawn, spawnSync } from "node:child_process";
import {
  copyFile,
  mkdir,
  mkdtemp,
  readFile,
  rm,
  writeFile,
} from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

const sourceScript = fileURLToPath(new URL("../release-public.mjs", import.meta.url));
const releaseRepository = "boyanilu/AIM-Knowledge-Base";
const releaseTagger = Object.freeze({
  name: "AIM Knowledge Base Release",
  email: "boyanilu@users.noreply.github.com",
});
const releaseTestEnvironment = Object.freeze({
  SAG_RELEASE_TEST_MODE: "1",
  SAG_PUBLIC_ALLOW_LOCAL_REMOTE: null,
  SAG_PUBLIC_REMOTE: null,
  SAG_PUBLIC_REPOSITORY: null,
  SAG_RELEASE_BRANCH: null,
});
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

function execute(command, args, { cwd, allowFailure = false, env = {} } = {}) {
  const childEnvironment = { ...process.env };
  for (const [name, value] of Object.entries(env)) {
    if (value === null) delete childEnvironment[name];
    else childEnvironment[name] = value;
  }
  const result = spawnSync(command, args, {
    cwd,
    encoding: "utf8",
    env: childEnvironment,
  });
  if (result.error) throw result.error;
  if (!allowFailure && result.status !== 0) {
    throw new Error(
      `${command} ${args.join(" ")} failed (${result.status})\n${result.stdout}${result.stderr}`,
    );
  }
  return result;
}

function git(cwd, ...args) {
  return execute("git", args, { cwd }).stdout.trim();
}

function bareGit(bareRepository, ...args) {
  return execute("git", [`--git-dir=${bareRepository}`, ...args]).stdout.trim();
}

function bareRefExists(bareRepository, ref) {
  return execute("git", [`--git-dir=${bareRepository}`, "show-ref", "--verify", "--quiet", ref], {
    allowFailure: true,
  }).status === 0;
}

function runRelease(repository, ...args) {
  return runReleaseWithEnvironment(repository, args);
}

function runReleaseWithEnvironment(repository, args, env = {}) {
  return execute(process.execPath, ["scripts/release-public.mjs", ...args], {
    cwd: repository,
    allowFailure: true,
    env: { ...releaseTestEnvironment, ...env },
  });
}

function createReleaseTag(repository, tag, commit) {
  execute("git", ["tag", "-a", tag, commit, "-m", `AIM Knowledge Base ${tag}`], {
    cwd: repository,
    env: {
      GIT_AUTHOR_NAME: releaseTagger.name,
      GIT_AUTHOR_EMAIL: releaseTagger.email,
      GIT_COMMITTER_NAME: releaseTagger.name,
      GIT_COMMITTER_EMAIL: releaseTagger.email,
    },
  });
}

function runInteractiveRelease(repository, args, beforeConfirm) {
  const versionIndex = args.indexOf("--tag-only") + 1;
  const tag = `v${String(args[versionIndex] || "").replace(/^v/, "")}`;
  const childEnvironment = { ...process.env };
  for (const [name, value] of Object.entries(releaseTestEnvironment)) {
    if (value === null) delete childEnvironment[name];
    else childEnvironment[name] = value;
  }

  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, ["scripts/release-public.mjs", ...args], {
      cwd: repository,
      env: childEnvironment,
      stdio: ["pipe", "pipe", "pipe"],
    });
    child.stdout.setEncoding("utf8");
    child.stderr.setEncoding("utf8");
    let stdout = "";
    let stderr = "";
    let confirmed = false;
    const timeout = setTimeout(() => {
      child.kill();
      reject(new Error(`release confirmation timed out\n${stdout}${stderr}`));
    }, 15_000);

    child.stdout.on("data", (chunk) => {
      stdout += chunk;
      if (confirmed || !stdout.includes(`Type ${tag} to continue:`)) return;
      confirmed = true;
      try {
        beforeConfirm();
        child.stdin.end(`${tag}\n`);
      } catch (error) {
        child.kill();
        clearTimeout(timeout);
        reject(error);
      }
    });
    child.stderr.on("data", (chunk) => {
      stderr += chunk;
    });
    child.on("error", (error) => {
      clearTimeout(timeout);
      reject(error);
    });
    child.on("close", (status) => {
      clearTimeout(timeout);
      if (!confirmed) {
        reject(new Error(`release exited before confirmation\n${stdout}${stderr}`));
        return;
      }
      resolve({ status, stdout, stderr });
    });
  });
}

async function writeJson(filename, value) {
  await mkdir(path.dirname(filename), { recursive: true });
  await writeFile(filename, `${JSON.stringify(value, null, 2)}\n`);
}

function versionBadge(version) {
  return `<a href="https://github.com/${releaseRepository}/releases"><img alt="AIM Knowledge Base" src="https://img.shields.io/badge/AIM-v${version}-18181b" /></a>\n`;
}

async function createFixture(t) {
  const root = await mkdtemp(path.join(os.tmpdir(), "aim-release-public-"));
  t.after(async () => rm(root, { recursive: true, force: true }));

  const remote = path.join(root, `${releaseRepository}.git`);
  const repository = path.join(root, "public-clone");
  await mkdir(path.dirname(remote), { recursive: true });
  execute("git", ["init", "--bare", remote]);
  execute("git", ["init", "-b", "main", repository]);
  git(repository, "config", "user.name", "Release Test");
  git(repository, "config", "user.email", "release-test@example.com");

  await mkdir(path.join(repository, "scripts"), { recursive: true });
  await copyFile(sourceScript, path.join(repository, "scripts", "release-public.mjs"));
  await writeFile(
    path.join(repository, "CHANGELOG.md"),
    "# Changelog\n\n## [Unreleased]\n\n### Added\n\n- next public change\n\n## [1.2.2] - 2026-01-01\n\n- previous release\n",
  );
  await writeFile(path.join(repository, "README.md"), versionBadge("1.2.2"));
  await writeFile(path.join(repository, "README-CN.md"), versionBadge("1.2.2"));
  await writeJson(path.join(repository, "apps/desktop/release-policy.json"), { repository: releaseRepository });
  await mkdir(path.join(repository, "apps", "api", "sag_api"), { recursive: true });
  await writeFile(
    path.join(repository, "apps", "api", "sag_api", "__init__.py"),
    '__version__ = "1.2.2"\n',
  );

  for (const application of ["desktop", "web"]) {
    const appRoot = path.join(repository, "apps", application);
    await writeJson(path.join(appRoot, "package.json"), {
      name: `@sag/${application}`,
      version: "1.2.2",
    });
    await writeJson(path.join(appRoot, "package-lock.json"), {
      name: `@sag/${application}`,
      version: "1.2.2",
      lockfileVersion: 3,
      packages: {
        "": {
          name: `@sag/${application}`,
          version: "1.2.2",
        },
      },
    });
  }

  git(repository, "add", ".");
  git(repository, "commit", "-m", "feat: public baseline");
  git(repository, "tag", "-a", "v1.2.2", "-m", "AIM Knowledge Base v1.2.2");
  git(repository, "remote", "add", "origin", remote);
  git(repository, "push", "--atomic", "-u", "origin", "main", "refs/tags/v1.2.2");
  bareGit(remote, "symbolic-ref", "HEAD", "refs/heads/main");

  return { remote, repository, root };
}

async function prepareAndPushReleaseCommit(fixture) {
  const prepared = runRelease(fixture.repository, "--prepare", "1.3.0");
  assert.equal(prepared.status, 0, prepared.stderr);
  git(fixture.repository, "add", "--", ...releaseFiles);
  git(fixture.repository, "commit", "-m", "release: v1.3.0");
  git(fixture.repository, "push", "origin", "main");
  return git(fixture.repository, "rev-parse", "HEAD");
}

test("patch calculation never promotes a minor version, and only the next patch can be prepared", async (t) => {
  const { repository } = await createFixture(t);
  for (const [current, expected] of [["v0.0.9", "0.0.10"], ["0.1.0", "0.1.1"], ["0.1.99", "0.1.100"]]) {
    assert.equal(runRelease(repository, "--next-patch", current).stdout.trim(), expected);
  }
  assert.equal(runRelease(repository, "--next-patch").stdout.trim(), "1.2.3");
  for (const rejected of ["1.2.4", "1.3.1", "2.0.1"]) {
    assert.match(runRelease(repository, "--prepare", rejected).stderr, /expected next patch 1\.2\.3/);
  }
  assert.equal(git(repository, "status", "--porcelain"), "");
  assert.equal(runRelease(repository, "--prepare", "1.2.3").status, 0);
  git(repository, "commit", "-am", "release: v1.2.3");
  git(repository, "push", "origin", "main");
  const result = runRelease(repository, "--tag-only", "1.2.3", "--yes");
  assert.equal(result.status, 0, result.stderr);
  assert.match(result.stdout, /workflow run release\.yml .* --ref v1\.2\.3/);
});

test("release notes link to the actual Windows baseline and roll up intervening patches", async (t) => {
  const { repository } = await createFixture(t);
  const notes = (current, desktop) => runRelease(repository, "--published-notes", current, desktop);
  await writeFile(path.join(repository, "CHANGELOG.md"),
    ["0.2.0", "0.1.2", "0.1.1", "0.1.0", "0.0.10", "0.0.9", "0.0.8"]
      .map(v => `## [${v}] - 2026-01-01\n\n- change ${v}\n`).join("\n"));
  const patch = notes("v0.0.10", "0.0.8");
  assert.equal(patch.status, 0, patch.stderr);
  assert.match(patch.stdout, /no installer.*releases\/tag\/v0\.0\.8/);
  assert.match(patch.stdout, /change 0\.0\.10/);
  assert.doesNotMatch(patch.stdout, /change 0\.0\.9/);
  assert.deepEqual(notes("v0.1.0", "0.0.8").stdout.match(/change [\d.]+/g),
    ["change 0.1.0", "change 0.0.10", "change 0.0.9"]);
  const full = notes("v0.2.0", "0.1.0");
  assert.equal(full.status, 0, full.stderr);
  assert.match(full.stdout, /<summary>v0\.1\.2 release notes<\/summary>[^]*change 0\.1\.2[^]*<\/details>/);
  assert.deepEqual(full.stdout.match(/change [\d.]+/g), ["change 0.2.0", "change 0.1.2", "change 0.1.1"]);
  assert.notEqual(notes("v0.2.0", "0.0.7").status, 0);
  assert.notEqual(notes("v0.1.1", "0.2.0").status, 0);
});

test("--prepare only edits local release metadata on a dirty feature branch", async (t) => {
  const fixture = await createFixture(t);
  git(fixture.repository, "switch", "-c", "sync/internal-snapshot");
  await writeFile(path.join(fixture.repository, "sync-change.txt"), "public snapshot\n");
  const headBefore = git(fixture.repository, "rev-parse", "HEAD");
  const remoteMainBefore = bareGit(fixture.remote, "rev-parse", "refs/heads/main");
  git(fixture.repository, "remote", "set-url", "origin", path.join(fixture.root, "unreachable.git"));

  const current = runRelease(fixture.repository, "--verify", "v1.2.2");
  assert.equal(current.status, 0, current.stderr);
  assert.equal(runRelease(fixture.repository, "--notes", "1.2.2").stdout, "- previous release\n");
  const preflight = runRelease(fixture.repository, "--prepare", "1.3.0", "--dry-run");
  assert.equal(preflight.status, 0, preflight.stderr);
  assert.equal(git(fixture.repository, "diff", "HEAD"), "");

  const result = runRelease(fixture.repository, "--prepare", "1.3.0");

  assert.equal(result.status, 0, `${result.stdout}${result.stderr}`);
  assert.match(result.stdout, /no files were staged or committed, and no remote or tag was touched/);
  assert.equal(git(fixture.repository, "rev-parse", "HEAD"), headBefore);
  assert.equal(bareGit(fixture.remote, "rev-parse", "refs/heads/main"), remoteMainBefore);
  assert.equal(git(fixture.repository, "diff", "--cached", "--name-only"), "");
  assert.equal(git(fixture.repository, "tag", "--list", "v1.3.0"), "");
  assert.equal(
    JSON.parse(await readFile(path.join(fixture.repository, "apps", "desktop", "package.json"), "utf8")).version,
    "1.3.0",
  );
  for (const readme of ["README.md", "README-CN.md"]) {
    assert.equal(await readFile(path.join(fixture.repository, readme), "utf8"), versionBadge("1.3.0"));
  }
  const changelog = await readFile(path.join(fixture.repository, "CHANGELOG.md"), "utf8");
  assert.match(changelog, /^## \[Unreleased\]\n\n## \[1\.3\.0\] - \d{4}-\d{2}-\d{2}$/m);
  const verified = runRelease(fixture.repository, "--verify", "v1.3.0");
  assert.equal(verified.status, 0, verified.stderr);
  assert.equal(runRelease(fixture.repository, "--notes", "v1.3.0").stdout, "### Added\n\n- next public change\n");
  assert.equal(runRelease(fixture.repository, "--notes", "v1.2.2").stdout, "- previous release\n");
});

test("--prepare validates both badges and pending notes before making any edits", async (t) => {
  const { repository } = await createFixture(t);
  const readme = path.join(repository, "README-CN.md");
  await writeFile(readme, "SAG-v1.2.2-18181b\n");
  const badBadge = runRelease(repository, "--prepare", "1.3.0", "--dry-run");
  assert.notEqual(badBadge.status, 0);
  assert.match(badBadge.stderr, /README-CN\.md/);
  await writeFile(readme, versionBadge("1.2.2"));

  const changelog = path.join(repository, "CHANGELOG.md");
  const contents = await readFile(changelog, "utf8");
  await writeFile(changelog, contents.replace("### Added\n\n- next public change\n\n", ""));
  const before = git(repository, "diff", "HEAD");
  for (const flags of [["--dry-run"], []]) {
    const result = runRelease(repository, "--prepare", "1.3.0", ...flags);
    assert.notEqual(result.status, 0);
    assert.match(result.stderr, /Unreleased/);
    assert.equal(git(repository, "diff", "HEAD"), before);
  }
});

test("--verify and --notes reject malformed or ambiguous release sections", async (t) => {
  const { repository } = await createFixture(t);
  const changelog = path.join(repository, "CHANGELOG.md");
  const heading = "## [1.2.2] - 2026-01-01";
  for (const contents of [
    "## v1.2.2 · 2026-01-01\n\n- legacy heading",
    "## [1.2.2] - missing-date\n\n- undated",
    `${heading}\n\n## [1.2.1] - 2025-12-01\n\n- earlier change`,
    `${heading}\n\n- one\n\n${heading}\n\n- two`,
  ]) {
    await writeFile(changelog, contents);
    for (const mode of ["--verify", "--notes"]) {
      const result = runRelease(repository, mode, "v1.2.2");
      assert.notEqual(result.status, 0);
      assert.match(result.stderr, /CHANGELOG\.md/);
    }
  }
});

test("local release remotes require explicit SAG_RELEASE_TEST_MODE", async (t) => {
  const fixture = await createFixture(t);
  await prepareAndPushReleaseCommit(fixture);

  const result = runReleaseWithEnvironment(
    fixture.repository,
    ["--tag-only", "1.3.0", "--yes"],
    { SAG_RELEASE_TEST_MODE: null },
  );

  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /expected boyanilu\/AIM-Knowledge-Base/);
  assert.equal(bareRefExists(fixture.remote, "refs/tags/v1.3.0"), false);
});

test("--tag-only rejects a push URL pointing at the historical SAG repository", async (t) => {
  const { repository } = await createFixture(t);
  git(repository, "remote", "set-url", "--push", "origin", "https://github.com/Zleap-AI/SAG.git");
  const result = runRelease(repository, "--tag-only", "1.3.0", "--dry-run");
  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /origin push URL .*expected boyanilu\/AIM-Knowledge-Base/);
});

test("release target environment overrides are rejected", async (t) => {
  const fixture = await createFixture(t);

  const result = runReleaseWithEnvironment(
    fixture.repository,
    ["--tag-only", "1.3.0", "--yes"],
    { SAG_RELEASE_BRANCH: "release" },
  );

  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /release target is fixed at origin boyanilu\/AIM-Knowledge-Base main/);
  assert.match(result.stderr, /SAG_RELEASE_BRANCH/);
});

test("--tag-only rejects multiple fetch URLs", async (t) => {
  const fixture = await createFixture(t);
  const secondRemote = path.join(fixture.root, "second-fetch.git");
  execute("git", ["init", "--bare", secondRemote]);
  git(fixture.repository, "remote", "set-url", "--add", "origin", secondRemote);

  const result = runRelease(fixture.repository, "--tag-only", "1.3.0", "--yes");

  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /origin must have exactly one fetch URL; found 2/);
  assert.equal(bareRefExists(fixture.remote, "refs/tags/v1.3.0"), false);
  assert.equal(bareRefExists(secondRemote, "refs/tags/v1.3.0"), false);
});

test("--tag-only rejects multiple push URLs before any destination changes", async (t) => {
  const fixture = await createFixture(t);
  const secondRemote = path.join(fixture.root, "second-push.git");
  execute("git", ["init", "--bare", secondRemote]);
  git(fixture.repository, "remote", "set-url", "--add", "--push", "origin", fixture.remote);
  git(fixture.repository, "remote", "set-url", "--add", "--push", "origin", secondRemote);

  const result = runRelease(fixture.repository, "--tag-only", "1.3.0", "--yes");

  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /origin must have exactly one push URL; found 2/);
  assert.equal(bareRefExists(fixture.remote, "refs/tags/v1.3.0"), false);
  assert.equal(bareRefExists(secondRemote, "refs/tags/v1.3.0"), false);
});

test("--tag-only publishes an annotated tag at exact remote main without changing main", async (t) => {
  const fixture = await createFixture(t);
  // Historical SAG tags can coexist locally with the independent AIM version line.
  git(fixture.repository, "tag", "v1.9.2", "HEAD");
  const preparedCommit = await prepareAndPushReleaseCommit(fixture);
  const remoteMainBefore = bareGit(fixture.remote, "rev-parse", "refs/heads/main");

  const preflight = runRelease(fixture.repository, "--tag-only", "v1.3.0", "--dry-run");
  assert.equal(preflight.status, 0, preflight.stderr);
  assert.equal(git(fixture.repository, "tag", "--list", "v1.3.0"), "");
  assert.equal(bareRefExists(fixture.remote, "refs/tags/v1.3.0"), false);
  assert.equal(bareGit(fixture.remote, "rev-parse", "refs/heads/main"), remoteMainBefore);

  const result = runRelease(fixture.repository, "--tag-only", "1.3.0", "--yes");

  assert.equal(result.status, 0, `${result.stdout}${result.stderr}`);
  assert.equal(remoteMainBefore, preparedCommit);
  assert.equal(bareGit(fixture.remote, "rev-parse", "refs/heads/main"), remoteMainBefore);
  assert.equal(bareGit(fixture.remote, "cat-file", "-t", "refs/tags/v1.3.0"), "tag");
  assert.equal(
    bareGit(fixture.remote, "rev-parse", "refs/tags/v1.3.0^{commit}"),
    remoteMainBefore,
  );
  assert.equal(
    bareGit(
      fixture.remote,
      "for-each-ref",
      "--format=%(taggername)|%(taggeremail)|%(subject)",
      "refs/tags/v1.3.0",
    ),
    `${releaseTagger.name}|<${releaseTagger.email}>|AIM Knowledge Base v1.3.0`,
  );
});

test("--tag-only safely retries an unpublished local annotated tag", async (t) => {
  const fixture = await createFixture(t);
  const preparedCommit = await prepareAndPushReleaseCommit(fixture);
  createReleaseTag(fixture.repository, "v1.3.0", preparedCommit);
  assert.equal(bareRefExists(fixture.remote, "refs/tags/v1.3.0"), false);

  const result = runRelease(fixture.repository, "--tag-only", "1.3.0", "--yes");

  assert.equal(result.status, 0, `${result.stdout}${result.stderr}`);
  assert.equal(bareGit(fixture.remote, "cat-file", "-t", "refs/tags/v1.3.0"), "tag");
  assert.equal(
    bareGit(fixture.remote, "rev-parse", "refs/tags/v1.3.0^{commit}"),
    preparedCommit,
  );
});

test("--tag-only rejects a local tag that does not point to exact remote main", async (t) => {
  const fixture = await createFixture(t);
  await prepareAndPushReleaseCommit(fixture);
  const previousCommit = git(fixture.repository, "rev-parse", "v1.2.2^{commit}");
  createReleaseTag(fixture.repository, "v1.3.0", previousCommit);

  const result = runRelease(fixture.repository, "--tag-only", "1.3.0", "--yes");

  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /local v1\.3\.0 points to .* expected public main/);
  assert.equal(bareRefExists(fixture.remote, "refs/tags/v1.3.0"), false);
});

test("--tag-only rejects an unpublished local tag with an arbitrary tagger", async (t) => {
  const fixture = await createFixture(t);
  const preparedCommit = await prepareAndPushReleaseCommit(fixture);
  git(fixture.repository, "tag", "-a", "v1.3.0", preparedCommit, "-m", "wrong tagger");

  const result = runRelease(fixture.repository, "--tag-only", "1.3.0", "--yes");

  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /tagger must be AIM Knowledge Base Release <boyanilu@users\.noreply\.github\.com>/);
  assert.equal(bareRefExists(fixture.remote, "refs/tags/v1.3.0"), false);
});

test("--tag-only rejects a local main that is ahead of remote main", async (t) => {
  const fixture = await createFixture(t);
  await prepareAndPushReleaseCommit(fixture);
  await writeFile(path.join(fixture.repository, "local-only.txt"), "not reviewed\n");
  git(fixture.repository, "add", "local-only.txt");
  git(fixture.repository, "commit", "-m", "fix: unreviewed local change");

  const result = runRelease(fixture.repository, "--tag-only", "1.3.0", "--yes");

  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /must exactly match origin\/main/);
  assert.equal(bareRefExists(fixture.remote, "refs/tags/v1.3.0"), false);
});

test("--tag-only rejects a local main that is behind remote main", async (t) => {
  const fixture = await createFixture(t);
  await prepareAndPushReleaseCommit(fixture);
  const otherClone = path.join(fixture.root, "other-clone");
  execute("git", ["clone", fixture.remote, otherClone]);
  git(otherClone, "config", "user.name", "Other Writer");
  git(otherClone, "config", "user.email", "other@example.com");
  await writeFile(path.join(otherClone, "remote-only.txt"), "advanced remotely\n");
  git(otherClone, "add", "remote-only.txt");
  git(otherClone, "commit", "-m", "fix: advance public main");
  git(otherClone, "push", "origin", "main");

  const result = runRelease(fixture.repository, "--tag-only", "1.3.0", "--yes");

  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /must exactly match origin\/main/);
  assert.equal(bareRefExists(fixture.remote, "refs/tags/v1.3.0"), false);
});

test("--tag-only revalidates main after interactive confirmation", async (t) => {
  const fixture = await createFixture(t);
  await prepareAndPushReleaseCommit(fixture);
  const otherClone = path.join(fixture.root, "confirmation-race-clone");
  execute("git", ["clone", fixture.remote, otherClone]);
  git(otherClone, "config", "user.name", "Other Writer");
  git(otherClone, "config", "user.email", "other@example.com");
  await writeFile(path.join(otherClone, "after-confirmation.txt"), "advance during confirmation\n");
  git(otherClone, "add", "after-confirmation.txt");
  git(otherClone, "commit", "-m", "fix: advance during release confirmation");

  const result = await runInteractiveRelease(
    fixture.repository,
    ["--tag-only", "1.3.0"],
    () => git(otherClone, "push", "origin", "main"),
  );

  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /must exactly match origin\/main/);
  assert.equal(bareRefExists(fixture.remote, "refs/tags/v1.3.0"), false);
  assert.equal(git(fixture.repository, "tag", "--list", "v1.3.0"), "");
});

test("--tag-only revalidates stable tag ordering after confirmation", async (t) => {
  const fixture = await createFixture(t);
  const preparedCommit = await prepareAndPushReleaseCommit(fixture);
  const otherClone = path.join(fixture.root, "tag-race-clone");
  execute("git", ["clone", fixture.remote, otherClone]);
  createReleaseTag(otherClone, "v1.4.0", preparedCommit);

  const result = await runInteractiveRelease(
    fixture.repository,
    ["--tag-only", "1.3.0"],
    () => git(otherClone, "push", "origin", "refs/tags/v1.4.0"),
  );

  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /prepared version 1\.3\.0 must be greater than latest public tag v1\.4\.0/);
  assert.equal(bareRefExists(fixture.remote, "refs/tags/v1.3.0"), false);
  assert.equal(git(fixture.repository, "tag", "--list", "v1.3.0"), "");
});

test("--verify-latest accepts a release tag after public main advances", async (t) => {
  const fixture = await createFixture(t);
  const preparedCommit = await prepareAndPushReleaseCommit(fixture);
  const published = runRelease(fixture.repository, "--tag-only", "1.3.0", "--yes");
  assert.equal(published.status, 0, `${published.stdout}${published.stderr}`);
  git(fixture.repository, "switch", "--detach", "v1.3.0");

  const otherClone = path.join(fixture.root, "post-tag-main-clone");
  execute("git", ["clone", fixture.remote, otherClone]);
  git(otherClone, "config", "user.name", "Other Writer");
  git(otherClone, "config", "user.email", "other@example.com");
  await writeFile(path.join(otherClone, "post-tag.txt"), "normal public main advance\n");
  git(otherClone, "add", "post-tag.txt");
  git(otherClone, "commit", "-m", "fix: advance main after release tag");
  git(otherClone, "push", "origin", "main");

  const result = runRelease(
    fixture.repository,
    "--verify-latest",
    "v1.3.0",
    preparedCommit,
  );

  assert.equal(result.status, 0, `${result.stdout}${result.stderr}`);
  assert.match(result.stdout, /v1\.3\.0 is immutable, on public main, and newest/);
});

test("legacy positional release is rejected without changing files, main, or tags", async (t) => {
  const fixture = await createFixture(t);
  const headBefore = git(fixture.repository, "rev-parse", "HEAD");
  const remoteMainBefore = bareGit(fixture.remote, "rev-parse", "refs/heads/main");
  const result = runRelease(fixture.repository, "1.3.0", "--yes");

  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /positional release mode and --no-push were removed/);
  assert.equal(git(fixture.repository, "rev-parse", "HEAD"), headBefore);
  assert.equal(git(fixture.repository, "status", "--porcelain=v1", "--untracked-files=all"), "");
  assert.equal(bareGit(fixture.remote, "rev-parse", "refs/heads/main"), remoteMainBefore);
  assert.equal(bareRefExists(fixture.remote, "refs/tags/v1.3.0"), false);
});

test("--no-push is rejected by tag-only mode", async (t) => {
  const fixture = await createFixture(t);
  const result = runRelease(fixture.repository, "--tag-only", "1.3.0", "--no-push");

  assert.notEqual(result.status, 0);
  assert.match(result.stderr, /unknown --tag-only flag --no-push/);
  assert.equal(bareRefExists(fixture.remote, "refs/tags/v1.3.0"), false);
});
