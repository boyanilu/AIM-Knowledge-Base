import assert from "node:assert/strict";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";
import { localMineruPort, setLocalMineruPort } from "../src/local-mineru.ts";
import { windowsProfileEnvironment } from "../src/runtime-policy.ts";

test("one consented MinerU port is scoped to the Windows profile and can be revoked", t => {
  const directory = mkdtempSync(path.join(tmpdir(), "aim-profile-"));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  const env = windowsProfileEnvironment(directory);
  assert.equal(env.SAG_DSH_CONNECTION_FILE, path.join(directory, "dsh-connection.json"));
  assert.equal(env.SAG_DESKTOP_MINERU_PERMISSION, path.join(directory, "mineru-loopback-port"));
  assert.equal(localMineruPort(directory), null);
  setLocalMineruPort(directory, 12345);
  setLocalMineruPort(directory, 8001);
  for (const invalid of [-1, 80, 65536, 1.5, "8001", "http://localhost"]) {
    assert.throws(() => setLocalMineruPort(directory, invalid));
  }
  assert.equal(localMineruPort(directory), 8001);
  setLocalMineruPort(directory, null);
  assert.equal(localMineruPort(directory), null);
});
