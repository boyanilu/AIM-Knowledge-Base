import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { existsSync, readFileSync, realpathSync } from "node:fs";
import { dirname, isAbsolute, resolve } from "node:path";
import { fileURLToPath } from "node:url";

// Every CLI child process must exercise this build, including isolated npm installs.
const built = fileURLToPath(new URL("../../dist/cli.js", import.meta.url));
assert.ok(existsSync(built), "Missing dist/cli.js. Run npm run build before testing.");
const requested = process.env.AIMKB_CLI_TEST_ENTRY || built;
assert.ok(isAbsolute(requested), "The CLI test entry must be an absolute path to dist/cli.js");
export const cli = realpathSync(requested);
const manifest = (path) => JSON.parse(readFileSync(resolve(dirname(path), "../package.json"), "utf8"));
const digest = (path) => createHash("sha256").update(readFileSync(path)).digest("hex");
export const sha256 = digest(cli);
export const { name, version } = manifest(built);
const target = manifest(cli);
assert.equal(target.name, name, "The test entry belongs to another package");
assert.equal(target.version, version, "The test entry version differs from the build");
assert.equal(sha256, digest(built), "The test entry contents differ from the build");
