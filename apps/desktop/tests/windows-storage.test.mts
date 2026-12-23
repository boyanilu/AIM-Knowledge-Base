import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test, { type TestContext } from "node:test";

import { windowsProfileEnvironment, windowsStorage } from "../src/runtime-policy.ts";

function installation(t: TestContext) {
  const root = mkdtempSync(path.join(tmpdir(), "AIM 资料 100% "));
  t.after(() => rmSync(root, { recursive: true, force: true }));
  const roaming = path.join(root, "Roaming");
  const userData = path.join(roaming, "AIM Knowledge Base");
  const resources = path.join(root, "app", "resources");
  const data = path.join(root, "data");
  mkdirSync(data);
  return { root, roaming, userData, resources, data };
}

test("Windows install keeps the database, engine and documents outside app", t => {
  const { root, roaming, userData, resources, data } = installation(t);
  const storage = windowsStorage(userData, resources);
  assert.equal(storage.data, data);
  assert.equal(storage.cwd, path.join(root, "config"));
  assert.equal(storage.logs, path.join(root, "logs"));
  const env = windowsProfileEnvironment(userData, storage, roaming);
  assert.equal(env.SAG_DATABASE_URL, "sqlite+aiosqlite:///../data/sag.db");
  assert.equal(path.resolve(storage.cwd, env.SAG_DATA_DIR), path.join(data, "engine"));
  assert.equal(env.SAG_UPLOAD_DIR, path.join(data, "uploads"));
  assert.equal(env.SAG_DSH_CONNECTION_FILE, path.join(roaming, "AIM-KB", "connection.json"));
});

test("an empty new installation continues a legacy library, a retained local library wins", t => {
  const { userData, resources, data } = installation(t);
  const legacy = path.join(userData, ".data");
  mkdirSync(legacy, { recursive: true });
  writeFileSync(path.join(legacy, "sag.db"), "old");
  const existing = windowsStorage(userData, resources);
  assert.equal(existing.cwd, userData);
  assert.equal(existing.data, legacy);
  assert.equal(windowsProfileEnvironment(userData, existing).SAG_DATA_DIR, "./.data/engine");
  assert.equal(windowsProfileEnvironment(userData, existing).SAG_UPLOAD_DIR, path.join(legacy, "uploads"));
  mkdirSync(path.join(data, "uploads"));
  assert.equal(windowsStorage(userData, resources).data, data);
});

test("development and unpacked builds never store a library in packaging output", t => {
  const { root, userData } = installation(t);
  const unpacked = windowsStorage(userData, path.join(root, "win-unpacked", "resources"));
  assert.deepEqual(unpacked, windowsStorage(userData));
  assert.equal(unpacked.data, path.join(userData, ".data"));
});
