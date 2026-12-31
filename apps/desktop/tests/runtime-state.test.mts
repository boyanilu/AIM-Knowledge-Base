import assert from "node:assert/strict";
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import path from "node:path";
import test from "node:test";

import { resolveStableWebPort } from "../src/runtime-state.ts";

test("checks port 65535 on first launch and never probes outside the port range", async t => {
  const dir = mkdtempSync(path.join(tmpdir(), "sag-runtime-state-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const probes: number[] = [];
  const busy = async (port: number) => { probes.push(port); return false; };
  await assert.rejects(resolveStableWebPort(dir, 65536, busy), /between/);
  await assert.rejects(resolveStableWebPort(dir, 65535, busy), /No available local port/);
  assert.deepEqual(probes, [65535]);
  assert.equal(await resolveStableWebPort(dir, 65535, async port => port === 65535), 65535);
  await assert.rejects(resolveStableWebPort(dir, 0, busy), /between/);
  const fallback = mkdtempSync(path.join(dir, "fallback-"));
  assert.equal(await resolveStableWebPort(fallback, 65534, async port => port === 65535), 65535);
});

test("reuses the persisted web port when the preferred port becomes free later", async (t) => {
  const userDataDir = mkdtempSync(path.join(tmpdir(), "sag-runtime-state-"));
  t.after(() => rmSync(userDataDir, { recursive: true, force: true }));
  const stateFile = path.join(userDataDir, "desktop-runtime.json");
  const secretKey = "s".repeat(96);
  writeFileSync(stateFile, JSON.stringify({ secretKey }));

  const firstPort = await resolveStableWebPort(
    userDataDir,
    32100,
    async (port) => port === 32101,
  );
  assert.equal(firstPort, 32101);

  const checkedOnRestart: number[] = [];
  const secondPort = await resolveStableWebPort(
    userDataDir,
    32100,
    async (port) => {
      checkedOnRestart.push(port);
      return true;
    },
  );

  assert.equal(secondPort, 32101);
  assert.deepEqual(checkedOnRestart, [32101]);
  assert.deepEqual(JSON.parse(readFileSync(stateFile, "utf8")), {
    secretKey,
    webPort: 32101,
  });
});

test("waits for a transiently-busy persisted port to free instead of drifting", async (t) => {
  const userDataDir = mkdtempSync(path.join(tmpdir(), "sag-runtime-state-"));
  t.after(() => rmSync(userDataDir, { recursive: true, force: true }));
  const stateFile = path.join(userDataDir, "desktop-runtime.json");
  const secretKey = "s".repeat(96);
  writeFileSync(stateFile, JSON.stringify({ secretKey, webPort: 32100 }));

  // The prior instance still holds the socket for the first two checks, then
  // releases it (the common quit->relaunch race).
  let checks = 0;
  const sleeps: number[] = [];
  const resolved = await resolveStableWebPort(
    userDataDir,
    40000,
    async () => {
      checks += 1;
      return checks > 2;
    },
    { reusePollMs: 5, sleep: async (ms) => { sleeps.push(ms); } },
  );

  assert.equal(resolved, 32100);
  assert.equal(checks, 3);
  assert.deepEqual(sleeps, [5, 5]);
  // Origin must not drift: the persisted port is unchanged.
  assert.deepEqual(JSON.parse(readFileSync(stateFile, "utf8")), {
    secretKey,
    webPort: 32100,
  });
});

test("fails without suggesting an ineffective port override when the persisted port stays busy", async (t) => {
  const userDataDir = mkdtempSync(path.join(tmpdir(), "sag-runtime-state-"));
  t.after(() => rmSync(userDataDir, { recursive: true, force: true }));
  const stateFile = path.join(userDataDir, "desktop-runtime.json");
  const secretKey = "s".repeat(96);
  writeFileSync(stateFile, JSON.stringify({ secretKey, webPort: 32100 }));

  await assert.rejects(
    resolveStableWebPort(
      userDataDir,
      40000,
      async () => false, // never frees
      { reuseAttempts: 2, sleep: async () => {} },
    ),
    (error: unknown) => {
      assert.ok(error instanceof Error);
      assert.match(error.message, /held by another process/);
      assert.doesNotMatch(error.message, /SAG_DESKTOP_WEB_PORT/);
      return true;
    },
  );

  // No silent drift: the persisted origin is left untouched for a later retry.
  assert.deepEqual(JSON.parse(readFileSync(stateFile, "utf8")), {
    secretKey,
    webPort: 32100,
  });
});
