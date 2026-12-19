import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { lstatSync, mkdirSync, mkdtempSync, readFileSync, renameSync, rmSync } from "node:fs";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { list } from "tar";

const root = fileURLToPath(new URL("../", import.meta.url));
const artifacts = join(root, "artifacts");
const pkg = JSON.parse(readFileSync(join(root, "package.json"), "utf8"));
const sha256 = (file) => createHash("sha256").update(readFileSync(file)).digest("hex");

// Validate the actual archive independently of npm's files globs and Git ignores.
async function verifyArchive(archive) {
  const required = new Set(["package.json", "README.md", ...pkg.files]);
  const entries = [];
  await list({
    file: archive,
    strict: true,
    onReadEntry(entry) {
      const hash = createHash("sha256");
      entry.on("data", (chunk) => hash.update(chunk));
      entries.push({ path: entry.path, type: entry.type, hash });
    },
  });
  for (const { path, type, hash } of entries) {
    const name = path.slice("package/".length);
    assert(type === "File" && path.startsWith("package/") && required.delete(name),
      "Unexpected, duplicate or non-regular archive entry: " + path);
    assert.equal(hash.digest("hex"), sha256(join(root, name)), "Archive content differs: " + name);
  }
  assert(!required.size, "Missing from archive: " + [...required].join(", "));
}

async function pack(staging) {
  // The outer npm run pack has already run prepack. Do not trigger a second build.
  const npm = process.env.npm_execpath;
  assert(npm, "Run this script through npm run pack");
  const result = spawnSync(process.execPath, [
    npm, "pack", "--ignore-scripts", "--pack-destination", staging, "--json",
  ], { cwd: root, encoding: "utf8", stdio: ["ignore", "pipe", "inherit"] });
  if (result.error) throw result.error;
  if (result.status !== 0) {
    console.error("npm pack failed:", result.signal ?? result.status);
    process.exitCode = result.status ?? 1;
    return;
  }

  const reports = JSON.parse(result.stdout);
  assert.equal(reports.length, 1, "Expected a single npm archive");
  const filename = pkg.name.replace(/^@/, "").replace("/", "-") + "-" + pkg.version + ".tgz";
  assert(/^[\w.+-]+\.tgz$/.test(filename) && reports[0].filename === filename,
    "Unexpected npm archive name");
  const archive = join(staging, filename);
  assert(lstatSync(archive).isFile(), "Expected a regular npm archive");
  await verifyArchive(archive);
  const digest = sha256(archive).toUpperCase();
  // Same filesystem, so an unsuccessful validation cannot replace the last good package.
  renameSync(archive, join(artifacts, filename));
  console.log("artifacts/" + filename);
  console.log("SHA-256", digest);
}

mkdirSync(artifacts, { recursive: true });
assert(lstatSync(artifacts).isDirectory(), "Expected a local artifacts directory");
const staging = mkdtempSync(join(artifacts, ".pack-"));
try {
  await pack(staging);
} finally {
  rmSync(staging, { recursive: true, force: true });
}
