import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { readFile, writeFile } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import { mockDevice, api, client, expires, identity, info, session } from "./support/device.mjs";

const key = "synthetic-device-key-01";
const operationPath = client + "/operations/" + key;
const writePath = api + "/sources/A/documents/ingest";
const content = "private-synthetic-document-body";
const sensitive = /mock-sag-only|private-synthetic-document-body|synthetic-session|authorization:|bearer /i;
const document = {
  id: "D", source_id: "A", operation_id: "O", job_id: "J", filename: "demo.txt",
  content_type: "text/plain", size_bytes: content.length, status: "pending", chunk_count: 0,
  event_count: 0, progress: 0, token_usage: 0, error: null, created_at: expires, updated_at: expires,
};
const completed = { operation_id: "O", status: "completed", http_status: 201, response: document };
const pending = { operation_id: "O", status: "pending", http_status: null, response: null };
const lookup = ["GET", operationPath, true];
const submit = ["POST", writePath, true];
const digest = source => createHash("sha256")
  .update(JSON.stringify({ input: { text: content }, source })).digest("hex");

function check(result, exit = 0, code) {
  assert.doesNotMatch(result.stdout + result.stderr, sensitive);
  const output = JSON.parse(result.stdout);
  assert.equal(output.schema, "aimkb.cli.v1");
  assert.equal(result.code, exit, output.error?.message);
  assert.equal(output.ok, exit === 0);
  assert.equal(output.error?.code, code);
  return output.ok ? output.data : output.error;
}

async function fixture(t) {
  const state = { loseResponse: false };
  const writes = [];
  const mock = await mockDevice(t, ({ method, path, body, operationKey }) => {
    if (method === "GET" && path === operationPath)
      return state.operation ?? (writes.length ? { body: completed } : { status: 404 });
    if (method === "POST" && path === writePath) {
      writes.push({ key: operationKey, valid: body?.text === content });
      return state.loseResponse ? { stream: res => res.destroy() } : { status: 201, body: document };
    }
    return { status: 404 };
  });
  const { home, calls } = mock;
  const ingest = ({ text = content, operationKey = key, source = "A", wait = false } = {}) =>
    mock.run("document", "ingest", "--source", source, "--text", text,
      ...(operationKey ? ["--operation-key", operationKey] : []), ...(wait ? ["--wait"] : []), "--json");
  const get = () => mock.run("operation", "get", key, "--json");
  const file = join(home, "personal-operations.json");
  async function journal() {
    const raw = await readFile(file, "utf8");
    assert.doesNotMatch(raw, sensitive);
    const log = JSON.parse(raw);
    assert.equal(log.version, 1);
    const saved = log.entries.filter(entry => entry.key === key);
    assert.equal(saved.length, 1);
    const [entry] = saved;
    assert.equal(entry.endpoint, mock.origin + api);
    assert.equal(entry.subject, session.user.id);
    assert.equal(entry.serverId, info.server_id);
    assert.equal(entry.operation, "document.ingest");
    assert.equal(entry.digest, digest("A"));
    assert.equal(entry.attempted, true);
    return entry;
  }
  return { state, calls, writes, ingest, get, journal, file, origin: mock.origin };
}

test("operation get uses the device endpoint and enforces the SDK operation schema", async t => {
  const { get, calls, state, writes } = await fixture(t);
  state.operation = { body: pending };
  assert.deepEqual(check(await get()), pending);
  state.operation = { body: { ...completed, status: "made-up" } };
  check(await get(), 70, "INVALID_RESPONSE");
  assert.deepEqual(calls, [lookup, lookup]);
  assert.deepEqual(writes, []);
});

test("device ingest persists only a digest, recovers by key and rejects changed input", async t => {
  const { ingest, calls, writes, journal } = await fixture(t);
  const accepted = { ...document, operationKey: key };
  assert.deepEqual(check(await ingest()), accepted);
  assert.equal((await journal()).completed, true);
  assert.deepEqual(check(await ingest()), accepted);
  check(await ingest({ text: content + "-changed" }), 50, "CONFIG_CONFLICT");
  assert.deepEqual(calls, [...identity, submit, ...identity, lookup, ...identity]);
  assert.deepEqual(writes, [{ key, valid: true }]);
  assert.equal((await journal()).completed, true);
});

test("a lost device response and a missing receipt never authorize a second POST", async t => {
  const { ingest, calls, writes, journal, state } = await fixture(t);
  state.loseResponse = true;
  const lost = check(await ingest({ source: " A " }), 10, "NETWORK_UNREACHABLE");
  assert.equal(lost.details.operationKey, key);
  assert.equal(lost.details.outcome, "unknown");
  assert.equal((await journal()).completed, false);
  state.loseResponse = false;
  state.operation = { status: 404 };
  const missing = check(await ingest({ operationKey: null }), 30, "RESOURCE_NOT_FOUND");
  assert.equal(missing.details.outcome, "unknown");
  assert.equal(missing.details.operationKey, key);
  assert.equal((await journal()).completed, false);
  state.operation = { body: completed };
  assert.deepEqual(check(await ingest()), { ...document, operationKey: key });
  assert.equal((await journal()).completed, true);
  assert.deepEqual(calls, [...identity, submit, ...identity, lookup, ...identity, lookup]);
  assert.deepEqual(writes, [{ key, valid: true }]);
});

test("a pending legacy write stays uncertain until its original operation completes", async t => {
  const { ingest, calls, writes, journal, state, file, origin } = await fixture(t);
  await writeFile(file, JSON.stringify({ version: 1, entries: [{
    key, endpoint: origin + api, subject: session.user.id, serverId: info.server_id,
    operation: "document.ingest", digest: digest(" A "), attempted: true, completed: false, createdAt: expires,
  }] }));
  state.operation = { body: pending };
  const error = check(await ingest({ source: " A ", wait: true }), 11, "SERVICE_NOT_READY");
  assert.equal(error.details.operationKey, key);
  assert.equal(error.details.outcome, "unknown");
  assert.equal(error.details.status, "pending");
  assert.match(error.hint, /operation get/);
  assert.equal((await journal()).completed, false);
  state.operation = { body: completed };
  assert.deepEqual(check(await ingest({ operationKey: null })), { ...document, operationKey: key });
  assert.equal((await journal()).completed, true);
  assert.deepEqual(calls, [...identity, lookup, ...identity, lookup]);
  assert.deepEqual(writes, []);
});

test("invalid operation keys and ambiguous pause or resume targets fail before discovery", async t => {
  const { run, calls } = await mockDevice(t, () => ({ status: 404 }));
  for (const args of [
    ["ingest", "--source", "A", "--text", content, "--operation-key", "short"],
    ["pause", "D", "--source", "A", "--source", "B"],
    ["resume", "D", "--source", "A", "--source", "B"],
    ["resume", "../D", "--source", "A"],
    ["pause", "D", "--source", " "],
  ]) check(await run("document", ...args, "--json"), 2, "INVALID_ARGUMENT");
  assert.deepEqual(calls, []);
});

test("concurrent device processes sharing a key submit exactly one simulated write", async t => {
  const { ingest, calls, writes, journal } = await fixture(t);
  if (process.platform === "win32") {
    // Initialize the private directory's ACL with a separate completed submission.
    check(await ingest({ text: "setup", operationKey: key + "-setup" }));
    calls.length = writes.length = 0;
  }
  const results = await Promise.all([ingest(), ingest()]);
  assert.deepEqual(writes, [{ key, valid: true }]);
  assert.deepEqual(calls.sort(), [...identity, ...identity, submit, lookup].sort());
  const [accepted, replay] = results.sort((a, b) => a.code - b.code);
  const receipt = check(accepted);
  assert.deepEqual(receipt, { ...document, operationKey: key });
  // A lookup can race ahead of the POST or observe its completed receipt.
  if (replay.code === 0) assert.deepEqual(check(replay), receipt);
  else assert.equal(check(replay, 30, "RESOURCE_NOT_FOUND").details.outcome, "unknown");
  assert.equal((await journal()).completed, true);
});
