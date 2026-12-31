import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import path from "node:path";
import { parseArgs } from "node:util";
import { readEditionProfile } from "../../../scripts/edition-profile.cjs";

// Do not let a misplaced package decide which acceptance checks run.
export async function readBackendPackage(args) {
  const { values, positionals } = parseArgs({
    args, allowPositionals: true, options: { edition: { type: "string" } },
  });
  if (positionals.length > 1) throw new Error("Usage: test:windows-backend -- [win-unpacked] [--edition id]");
  const directory = path.resolve(positionals[0] ?? "release/win-unpacked");
  const parent = path.dirname(directory);
  const fromLayout = path.basename(path.dirname(parent)) === "release" ? path.basename(parent) : undefined;
  const expected = values.edition ?? fromLayout;
  if (fromLayout) assert.equal(expected, fromLayout, "Expected edition differs from the release directory");
  if (expected !== undefined && !/^[a-z][a-z0-9-]{0,31}$/.test(expected)) throw new Error("Invalid expected edition");
  const resources = path.join(directory, "resources");
  const manifest = JSON.parse(await readFile(path.join(resources, "runtime-manifest.json"), "utf8"));
  if (expected === undefined) assert.equal(manifest.edition, undefined, "Expected the public desktop package");
  else assert.equal(manifest.edition?.id, expected, `Expected desktop edition ${expected}`);
  const profile = expected && readEditionProfile(
    path.resolve(import.meta.dirname, "../../../editions", expected, "profile.json"), expected,
  );
  return { resources, manifest, profile };
}
