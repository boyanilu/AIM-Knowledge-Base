// Exercise NSIS itself, never the real product's registration, shortcuts or data.
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { randomUUID } from "node:crypto";
import {
  copyFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmdirSync, rmSync,
  unlinkSync, writeFileSync,
} from "node:fs";
import { createRequire } from "node:module";
import { tmpdir } from "node:os";
import path from "node:path";

if (process.platform !== "win32") throw new Error("Run this installer check on Windows.");
process.env.CSC_IDENTITY_AUTO_DISCOVERY = "false";
for (const key of ["CSC_LINK", "WIN_CSC_LINK", "SAG_UPDATE_BASE_URL", "SAG_UPDATE_GITHUB_REPOSITORY"]) {
  delete process.env[key];
}
const require = createRequire(import.meta.url);
const { build, Platform, Arch } = require("electron-builder");
const defaults = require("../electron-builder.config.cjs");
const guid = randomUUID();
const name = "aim-storage-test-" + guid.slice(0, 8);
const productName = "AIM Storage Test " + guid.slice(0, 8);
const displayName = productName + " New";
const temp = realpathSync(tmpdir());
const sandbox = mkdtempSync(path.join(temp, "aim-nsis-"));
const cache = path.join(realpathSync(process.env.LOCALAPPDATA), name + "-updater");
assert(!existsSync(cache), "Test cache must be unique");
const root = path.join(sandbox, "自选 目录");
const app = path.join(root, "app");
const other = path.join(sandbox, "other");
const otherApp = path.join(other, "app");
const nested = [otherApp, path.join(otherApp, "nested", "child"), path.join(other, "data", "other")];
const testFolders = [app, root, ...nested.map(folder => path.join(folder, "app"))];
const fixture = path.join(sandbox, "fixture");
const executable = productName + ".exe";
const uninstaller = "Uninstall " + executable;

async function installer(legacy) {
  // electron-builder normalizes file lists in place.
  const settings = structuredClone(defaults);
  const output = path.join(sandbox, legacy ? "previous" : "current");
  const config = {
    ...settings,
    appId: "invalid.example." + name,
    // Model the public desktop rename with the pre-existing program and data paths.
    productName: legacy ? productName : displayName,
    extraMetadata: { ...settings.extraMetadata, productName, name },
    directories: { ...settings.directories, output },
    win: { ...settings.win, executableName: productName, artifactName: "aim-fixture-setup.exe" },
    nsis: {
      ...settings.nsis, guid, shortcutName: legacy ? productName : displayName,
      createDesktopShortcut: false, createStartMenuShortcut: false, runAfterFinish: false,
    },
    publish: null,
  };
  if (legacy) {
    config.nsis.include = null; // undefined would auto-load assets/installer.nsh
    config.nsis.oneClick = true;
    config.nsis.allowToChangeInstallationDirectory = false;
  }
  await build({
    targets: Platform.WINDOWS.createTarget("nsis", Arch.x64),
    prepackaged: fixture, publish: "never", config,
  });
  return path.join(output, "aim-fixture-setup.exe");
}

function run(file, args, expected = 0) {
  assert.equal(realpathSync(file), file);
  assert(file.startsWith(sandbox + path.sep));
  // NSIS consumes /D and _? up to the end of the unquoted command line.
  const result = spawnSync(file, ["/S", "/currentuser", ...args], {
    cwd: sandbox, windowsHide: true, windowsVerbatimArguments: true, timeout: 60_000,
  });
  if (result.error) throw result.error;
  assert.equal(result.status, expected, path.basename(file) + " " + args.join(" "));
}

function uninstall(folder) {
  assert(testFolders.includes(folder) && realpathSync(folder) === folder && folder.startsWith(sandbox + path.sep));
  const copy = path.join(sandbox, "remove.exe");
  copyFileSync(path.join(folder, uninstaller), copy);
  run(copy, ["_?=" + folder]);
}

try {
  mkdirSync(path.join(fixture, "resources"), { recursive: true });
  writeFileSync(path.join(fixture, executable), "Test fixture, never run");
  writeFileSync(path.join(fixture, "resources", "app.asar"), "Test only");
  const setup = await installer(false);
  const previous = await installer(true);

  // A different application's per-user registry key is invisible to this installer.
  // Its program directory, descendants and sibling data must survive our installation.
  mkdirSync(path.join(otherApp, "resources"), { recursive: true });
  writeFileSync(path.join(otherApp, "resources", "app.asar"), "other");
  const sibling = path.join(other, "data", "a", "sag.db");
  mkdirSync(path.dirname(sibling), { recursive: true });
  writeFileSync(sibling, "sibling library");
  for (const destination of [other, ...nested]) {
    run(setup, ["/D=" + destination], 2);
    assert.equal(readFileSync(path.join(otherApp, "resources", "app.asar"), "utf8"), "other");
    assert(!existsSync(path.join(destination, "app", executable)));
  }

  run(previous, ["/D=" + root]);
  assert(existsSync(path.join(root, executable)));
  // Never call the old recursive uninstaller on a flat folder with user data.
  const oldConfig = path.join(root, ".env");
  writeFileSync(oldConfig, "old", { flag: "wx" });
  run(setup, ["--updated"], 2);
  assert.equal(readFileSync(oldConfig, "utf8"), "old");
  unlinkSync(oldConfig);
  run(setup, ["--updated"]);
  assert(!existsSync(path.join(root, executable)));
  assert(existsSync(path.join(app, executable)));
  const key = `HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\${guid}`;
  const publisher = execFileSync("reg.exe", ["query", key, "/v", "Publisher"], {
    encoding: "utf8", windowsHide: true,
  });
  assert.match(publisher, /Publisher\s+REG_SZ\s+aimlab\s*$/);
  const installedName = execFileSync("reg.exe", ["query", key, "/v", "DisplayName"], {
    encoding: "utf8", windowsHide: true,
  });
  assert.ok(installedName.includes(displayName));
  for (const folder of ["data", "config", "logs"]) assert(existsSync(path.join(root, folder)));

  const retained = [
    "data/sag.db", "data/engine/向量.arrow", "data/uploads/文 档.md",
    "data/.storage-upgrades/backups/old.db", "data/logs/errors.jsonl",
    "data/b/.edition", "data/b/sag.db", "data/b/engine/向量.arrow", "data/b/uploads/文 档.pdf",
    "config/.env", "logs/main.log", "unrelated.txt",
  ];
  for (const file of retained) {
    mkdirSync(path.dirname(path.join(root, file)), { recursive: true });
    writeFileSync(path.join(root, file), file, { flag: "wx" });
  }
  const verify = () => {
    assert.equal(readFileSync(sibling, "utf8"), "sibling library");
    for (const file of retained) assert.equal(readFileSync(path.join(root, file), "utf8"), file);
  };
  run(setup, ["/D=" + path.join(app, "nested")], 2);
  verify();
  writeFileSync(path.join(app, "obsolete"), "old program");
  run(setup, ["--updated"]);
  assert(!existsSync(path.join(app, "obsolete")));
  assert(existsSync(path.join(app, executable)));
  verify();
  uninstall(app);
  assert(!existsSync(app));
  verify();
  run(setup, ["/D=" + root]);
  assert(existsSync(path.join(app, executable)));
  verify();
  uninstall(app);
  verify();
  console.log("Verified foreign tree rejection, sibling install, legacy upgrade, in-place update, uninstall and reinstall.");
} finally {
  for (const folder of testFolders) {
    if (existsSync(path.join(folder, uninstaller))) uninstall(folder);
  }
  // electron-builder copies the installer into its per-user update cache.
  const cached = path.join(cache, "installer.exe");
  if (existsSync(cached)) {
    assert.equal(realpathSync(cached), cached);
    const bytes = readFileSync(cached);
    assert(["current", "previous"].some(version => {
      const source = path.join(sandbox, version, "aim-fixture-setup.exe");
      return existsSync(source) && bytes.equals(readFileSync(source));
    }));
    unlinkSync(cached);
    rmdirSync(cache);
  }
  assert.equal(path.dirname(realpathSync(sandbox)), temp);
  rmSync(sandbox, { recursive: true, force: true, maxRetries: 5 });
}
