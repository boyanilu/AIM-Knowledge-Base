import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { cpSync, existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import { readBackendPackage } from "../scripts/backend-package.mjs";
import { desktopEdition } from "../src/edition.ts";

test("desktop Web staging and Windows checks enforce the independently selected edition", async t => {
  const repo = realpathSync(mkdtempSync(path.join(tmpdir(), "aim-desktop-build-")));
  t.after(() => rmSync(repo, { recursive: true, force: true }));
  const source = fileURLToPath(new URL("../../../", import.meta.url));
  for (const name of ["scripts/edition-profile.cjs", "editions/default", "editions/a", "editions/b",
    "apps/desktop/scripts/edition.cjs", "apps/desktop/scripts/build-web.mjs", "apps/desktop/scripts/prepare-resources.mjs"]) {
    cpSync(path.join(source, name), path.join(repo, name), { recursive: true });
  }
  const desktop = path.join(repo, "apps/desktop");
  const web = path.join(repo, "apps/web");
  const backend = path.join(repo, "apps/api");
  mkdirSync(web);
  mkdirSync(path.join(backend, "sag_api"), { recursive: true });
  writeFileSync(path.join(backend, "sag_api/__init__.py"), '__version__ = "1.0.0"');
  writeFileSync(path.join(backend, process.platform === "win32" ? "sag-api.exe" : "sag-api"), "");
  writeFileSync(path.join(desktop, "package.json"), '{"version":"1.0.0"}');
  writeFileSync(path.join(web, "package.json"), JSON.stringify({ version: "1.0.0", scripts: { build: "node build.cjs" } }));
  writeFileSync(path.join(web, "build.cjs"), `
    const fs = require("node:fs");
    fs.mkdirSync(".next/standalone/node_modules", { recursive: true });
    fs.mkdirSync(".next/static");
    fs.writeFileSync(".next/standalone/server.js", process.env.NEXT_PUBLIC_AIM_EDITION || "public");
    if (process.env.FAIL_BUILD) process.exit(1);
  `);
  const run = (script: string, id?: string, fail = false) => {
    const result = spawnSync(process.execPath, ["scripts/" + script + ".mjs"], {
      cwd: desktop, encoding: "utf8", env: {
        ...process.env, SAG_PYTHON_DIST_DIR: backend, SAG_DESKTOP_API_PORT: "8000",
        AIM_EDITION_ID: id, SAG_EDITION_FILE: id && path.join(repo, "editions", id, "profile.json"),
        NEXT_PUBLIC_AIM_EDITION: undefined, FAIL_BUILD: fail ? "1" : undefined,
      },
    });
    if (fail) assert.notEqual(result.status, 0);
    else assert.equal(result.status, 0, result.stderr);
    return result.stderr;
  };
  const marker = path.join(web, ".next/desktop-edition");
  run("build-web", "a");
  assert.equal(JSON.parse(readFileSync(marker, "utf8")).edition, "a");
  assert.match(run("prepare-resources", undefined, true), /build marker/);
  run("prepare-resources", "a");
  run("build-web", undefined, true);
  assert.equal(existsSync(marker), false);
  assert.match(run("prepare-resources", undefined, true), /build marker/);
  run("build-web");
  assert.equal(JSON.parse(readFileSync(marker, "utf8")).edition, null);
  run("prepare-resources");
  assert.match(run("prepare-resources", "a", true), /build marker/);

  const named = path.join(desktop, "release/b/win-unpacked");
  const generic = path.join(desktop, "release/win-unpacked");
  const stage = (target: string, id?: string) => cpSync(
    path.join(desktop, "build", id ? "editions/" + id : "", "resources"),
    path.join(target, "resources"), { recursive: true },
  );
  stage(generic);
  assert.equal((await readBackendPackage([generic])).profile, undefined);
  await assert.rejects(readBackendPackage([generic, "--edition", "b"]), /Expected desktop edition b/);
  stage(named);
  await assert.rejects(readBackendPackage([named]), /Expected desktop edition b/);
  stage(named, "a");
  await assert.rejects(readBackendPackage([named, "--edition", "b"]), /Expected desktop edition b/);
  run("build-web", "b");
  run("prepare-resources", "b");
  stage(named, "b");
  const { resources, manifest, profile } = await readBackendPackage([named, "--edition", "b"]);
  assert.deepEqual(profile.features, ["pcd"]);
  assert.deepEqual(desktopEdition(true, resources, manifest.edition)?.features, profile.features);
  assert.equal(readFileSync(path.join(resources, "web/server.js"), "utf8"), "b");
});
