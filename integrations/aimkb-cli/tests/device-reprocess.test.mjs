import assert from "node:assert/strict";
import { randomBytes } from "node:crypto";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import { mockDevice, api, client, expires, identity } from "./support/device.mjs";

const source = "mock_source_16", document = "mock_document_16";
const route = api + "/sources/" + source + "/documents/" + document + "/reprocess";
const key = "device-reprocess-016";
const lookup = client + "/operations/" + key;
const receipt = {
  id: "job_16", type: "process_document", source_id: source, document_id: document,
  status: "queued", progress: 0, attempts: 0, error: null, operation_id: "op_16",
  created_at: expires, started_at: null, finished_at: null,
};
const finished = {
  ...receipt, status: "succeeded", progress: 1, attempts: 1, started_at: expires, finished_at: expires,
};
const jobPath = api + "/jobs/" + receipt.id;

async function fixture(t, confirmationRequired = false) {
  const writes = [];
  const issued = randomBytes(32).toString("base64url");
  const mock = await mockDevice(t, ({ method, path, body, operationKey }) => {
    if (path === jobPath) return { body: finished };
    if (path === lookup) return { body: {
      operation_id: receipt.operation_id, status: "completed", http_status: 200, response: receipt,
    } };
    if (method !== "POST" || path !== route) return { status: 404 };
    const matched = body?.confirmation_token === issued && Object.keys(body).length === 1;
    const expired = confirmationRequired === "expired";
    const challenge = expired || (confirmationRequired && !matched);
    writes.push({ correctKey: operationKey === key, empty: body === null, matched });
    if (!challenge) return { body: receipt };
    return { status: 409, body: { error: {
      code: "document_restart_required", restart_reason: expired ? "confirmation_expired" : "legacy_checkpoint",
      message: "Confirmation required " + issued, confirmation_token: issued,
    } } };
  });
  const { home, calls } = mock;
  function checkPrivate(value) {
    assert.equal(value.includes(issued), false, "Restart confirmation was disclosed");
    assert.doesNotMatch(value, /mock-sag-only|synthetic-session|authorization:|bearer /i);
  }
  async function run(args, exit = 0) {
    const result = await mock.run("document", "reprocess", document, "--source", source,
      "--operation-key", key, "--json", ...args);
    checkPrivate(result.stdout + result.stderr);
    const output = JSON.parse(result.stdout);
    assert.equal(result.code, exit, output.error?.message);
    assert.equal(output.schema, "aimkb.cli.v1");
    assert.equal(output.ok, exit === 0);
    const raw = await readFile(join(home, "personal-operations.json"), "utf8");
    checkPrivate(raw);
    const { entries } = JSON.parse(raw);
    assert.equal(entries.length, 1);
    assert.equal(entries[0].key, key);
    assert.equal(entries[0].operation, "document.reprocess");
    assert.match(entries[0].digest, /^[a-f0-9]{64}$/);
    if (!exit) assert.equal(entries[0].completed, true);
    return output.ok ? output.data : output.error;
  }
  return { run, calls, writes, issued };
}

test("device reprocess preserves the SDK receipt and recovers by key without another POST", async t => {
  const { run, calls, writes } = await fixture(t);
  const expected = { ...receipt, operationKey: key };
  assert.deepEqual(await run([]), expected);
  assert.deepEqual(await run([]), expected);
  assert.deepEqual(calls, [...identity, ["POST", route, true], ...identity, ["GET", lookup, true]]);
  assert.deepEqual(writes, [{ correctKey: true, empty: true, matched: false }]);
});

test("device reprocess redacts restart challenges and never confirms them automatically", async t => {
  const { run, calls, writes } = await fixture(t, true);
  const error = await run(["--wait"], 31);
  assert.equal(error.code, "DOCUMENT_NOT_READY");
  assert.equal(error.problemCode, "document_restart_required");
  assert.equal(error.details.outcome, "failed");
  assert.equal(error.details.operationKey, key);
  assert.match(error.hint, /\bUI\b|interface|web|browser|界面/i);
  assert.deepEqual(calls, [...identity, ["POST", route, true]]);
  assert.deepEqual(writes, [{ correctKey: true, empty: true, matched: false }]);
});

test("an expired device confirmation requires a new decision and cannot trigger another POST", async t => {
  const { run, calls, writes, issued } = await fixture(t, "expired");
  const error = await run(["--restart-confirmation", issued, "--wait"], 31);
  assert.equal(error.problemCode, "document_restart_required");
  assert.equal(error.details.stage, "restart_confirmation");
  assert.equal(error.details.accepted, false);
  assert.deepEqual(calls, [...identity, ["POST", route, true]]);
  assert.deepEqual(writes, [{ correctKey: true, empty: false, matched: true }]);
});

test("device reprocess with explicit confirmation waits for the exact process_document job", async t => {
  const { run, calls, writes, issued } = await fixture(t, true);
  const data = await run(["--restart-confirmation", issued, "--wait", "--timeout", "5000"]);
  assert.equal(data.operationKey, key);
  assert.equal(data.accepted, true);
  assert.equal(data.jobFinished, true);
  assert.equal(data.knowledgeAvailable, null);
  for (const [field, original] of Object.entries(receipt)) assert.equal(data[field], original);
  assert.deepEqual(data.job, finished);
  assert.deepEqual(calls, [...identity, ["POST", route, true], ["GET", jobPath, true]]);
  assert.deepEqual(writes, [{ correctKey: true, empty: false, matched: true }]);
});
