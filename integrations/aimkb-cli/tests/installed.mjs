// Exercise the archive outside the checkout so undeclared dependencies cannot resolve here.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join, resolve } from "node:path";
import { name, version } from "./support/entry.mjs";

assert.equal(name, "@aim-lab/aimkb-cli");
const archive = resolve("artifacts", name.slice(1).replace("/", "-") + "-" + version + ".tgz");
const project = mkdtempSync(join(tmpdir(), "aimkb cli "));
const options = { cwd: project, windowsHide: true, stdio: "inherit" };
try {
  execFileSync(process.execPath, [
    process.env.npm_execpath, "install", "--prefix", project, "--no-audit", "--no-fund",
    "--no-package-lock", "--ignore-scripts", archive,
  ], options);
  const dist = join(project, "node_modules", name, "dist");
  const skill = readFileSync(join(dist, "skills/aimkb-cli/SKILL.md"), "utf8");
  assert.equal(skill, readFileSync("../../skills/aimkb-cli/SKILL.md", "utf8"));
  assert.match(skill, /^---\r?\nname: aimkb-cli\r?\n/);
  const windows = process.platform === "win32";
  const cliOptions = {
    ...options, stdio: "pipe", encoding: "utf8",
    env: { ...process.env, SAG_CLI_CONFIG: join(project, "config.yaml") },
  };
  const output = execFileSync(windows ? "cmd.exe" : "./node_modules/.bin/aimkb",
    windows ? ["/d", "/c", "node_modules\\.bin\\aimkb.cmd --json version"] : ["--json", "version"],
    cliOptions);
  const result = JSON.parse(output);
  assert.deepEqual(result, { schema: "aimkb.cli.v1", ok: true, data: { name: "aimkb", version } });
  const event = JSON.parse(execFileSync(process.execPath,
    [join(dist, "cli.js"), "--output", "ndjson", "version"], cliOptions));
  assert.equal(event.schema, "aimkb.skill.ndjson.v1");
  assert.equal(event.event, "completed");
  assert.deepEqual(event.data, result.data);
  for (const { schema } of [result, event]) assert.ok(skill.includes(schema), `Missing ${schema} in packaged skill`);
  execFileSync(process.execPath, [resolve("tests/chain.mjs"), join(dist, "cli.js")], options);
} finally {
  rmSync(project, { recursive: true, force: true, maxRetries: 3 });
}
