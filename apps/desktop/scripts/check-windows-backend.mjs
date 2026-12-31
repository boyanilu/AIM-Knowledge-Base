// Run the shipped executable, including its Python imports and first-run defaults.
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { randomBytes } from "node:crypto";
import { once } from "node:events";
import { access, mkdir, mkdtemp, readdir, readFile, rm, stat } from "node:fs/promises";
import { tmpdir } from "node:os";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";

import { waitForHttp } from "../dist/managed-process.js";
import { desktopEdition, runtimeEnvironment, verifyEdition } from "../dist/edition.js";
import { desktopApiEnvironment, editionProfileEnvironment, editionStorage, storageBootstrapPolicy, windowsProfileEnvironment, windowsStorage } from "../dist/runtime-policy.js";
import { resolveApiPort } from "../dist/runtime-ports.js";
import { readBackendPackage } from "./backend-package.mjs";

if (process.platform !== "win32") throw new Error("Run this check on Windows after package:win.");
const { resources, manifest, profile: expected } = await readBackendPackage(process.argv.slice(2));
const edition = desktopEdition(true, resources, manifest.edition);
if (expected) assert.deepEqual(edition.features, expected.features, "Unexpected features in the Windows package");
const executable = path.join(resources, "backend/sag-api/sag-api.exe");
await access(executable);
const internal = path.join(path.dirname(executable), "_internal");
const metadata = (await readdir(internal)).filter(name => /^sag_api-.*\.dist-info$/i.test(name));
assert.equal(metadata.length, 1);
await access(path.join(internal, metadata[0], "METADATA"));
await assert.rejects(access(path.join(internal, metadata[0], "direct_url.json")), { code: "ENOENT" });
const host = "127.0.0.1";
const port = await resolveApiPort(host, 0, 0);
const api = desktopApiEnvironment(host, port);
const token = randomBytes(32).toString("hex");
const directory = await mkdtemp(path.join(tmpdir(), "AIM 测试 "));
const roaming = path.join(directory, "Roaming");
const userData = path.join(roaming, manifest.productName ?? "AIM Knowledge Base");
const root = path.join(directory, "安装 目录");
const installed = path.join(root, "app", "resources");
const storage = edition ? editionStorage(userData, edition, installed) : windowsStorage(userData, installed);
const profile = edition
  ? editionProfileEnvironment(userData, storage, edition, api.SAG_DSH_PUBLIC_URL, "http://localhost:32100")
  : windowsProfileEnvironment(userData, storage, roaming);
await mkdir(storage.cwd, { recursive: true });
await mkdir(storage.data, { recursive: true });
const child = spawn(executable, [], {
  cwd: storage.cwd,
  windowsHide: true,
  stdio: ["ignore", "inherit", "inherit"],
  env: {
    ...Object.fromEntries(Object.entries(runtimeEnvironment(edition)).filter(([key]) => !/^SAG_/i.test(key))),
    ...api,
    ...profile,
    SAG_ENVIRONMENT: "prod",
    SAG_SECRET_KEY: randomBytes(48).toString("hex"),
    SAG_DESKTOP_CONTROL_TOKEN: token,
    SAG_STORAGE_BOOTSTRAP_POLICY: storageBootstrapPolicy(process.platform),
    LITELLM_LOCAL_MODEL_COST_MAP: "True",
  },
});
const closed = once(child, "close");
const controller = new AbortController();
const url = api.SAG_DSH_PUBLIC_URL;
try {
  await Promise.race([
    waitForHttp(url + "/api/v1/system/ready", 60_000, controller.signal),
    closed.then(([code]) => { throw new Error("Windows API exited before readiness: " + code); }),
  ]);
  if (edition) {
    await verifyEdition(url, edition, profile.SAG_DSH_CONNECTION_FILE, controller.signal);
    assert.equal((await readFile(path.join(storage.data, ".edition"), "utf8")).trim(), edition.id);
    await assert.rejects(access(path.join(roaming, "AIM-KB", "connection.json")), { code: "ENOENT" });
    await assert.rejects(access(path.join(root, "data", "sag.db")), { code: "ENOENT" });
    const search = await fetch(url + "/api/v1/manufacturing/pcd/search", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
    });
    assert.equal(search.status, edition.features.includes("pcd") ? 401 : 404);
  } else {
    const capabilities = await (await fetch(url + "/api/v1/system/capabilities")).json();
    assert.equal(capabilities.embedding_model, "qwen3-vl-embedding");
    assert.equal(capabilities.image_embedding_enabled, true);
    assert.equal(capabilities.max_upload_mb, 256);
    await access(path.join(root, "config", ".env"));
  }
  assert((await stat(path.join(storage.data, "sag.db"))).size > 0);
  await assert.rejects(access(path.join(userData, ".data")), { code: "ENOENT" });
  await assert.rejects(access(path.join(root, "config", ".data")), { code: "ENOENT" });
  const connection = JSON.parse(await readFile(profile.SAG_DSH_CONNECTION_FILE, "utf8"));
  assert.equal(connection.apiUrl, url + "/api/v1");
  assert.equal(connection.mcpUrl, url + "/mcp/");
  const stop = await fetch(url + "/_desktop/shutdown", {
    method: "POST", headers: { "x-sag-desktop-token": token }, signal: AbortSignal.timeout(5000),
  });
  assert.equal((await stop.json()).stopping, true);
  const [code] = await Promise.race([
    closed,
    delay(20_000, null, { ref: false }).then(() => { throw new Error("Windows API shutdown timed out"); }),
  ]);
  assert.equal(code, 0);
  console.log("Verified Windows API readiness, installed data and config paths, DSH discovery and graceful shutdown.");
} finally {
  controller.abort();
  if (child.exitCode === null && child.pid) child.kill();
  await closed.catch(() => {});
  await rm(directory, { recursive: true, force: true, maxRetries: 5 });
}
