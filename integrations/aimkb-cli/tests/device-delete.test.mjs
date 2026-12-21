import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import { mockDevice, api, client, expires, identity } from "./support/device.mjs";

const source = "mock_source_17", target = "temporary_doc_17", control = "control_doc_17";
const docs = api + "/sources/" + source + "/documents";
const route = docs + "/" + target;
const key = "device-delete-017";
const lookup = client + "/operations/" + key;
const receipt = {
  id: "job_17", type: "delete_document", source_id: source, document_id: target,
  status: "queued", progress: 0, attempts: 0, error: null, operation_id: "op_17",
  created_at: expires, started_at: null, finished_at: null,
};
const jobPath = api + "/jobs/" + receipt.id;
const submit = [...identity, ["DELETE", route, true]];
const sensitive = /mock-sag-only|synthetic-session|authorization:|bearer /i;

async function fixture(t, outcome = "succeeded") {
  // These two rows belong to this test alone. The mock never deletes a file on disk.
  const documents = new Map();
  documents.set(target, { id: target, source_id: source, filename: "合成目标17.md", status: "ready" });
  const neighbor = { id: control, source_id: source, filename: "合成对照17.md", status: "ready" };
  documents.set(control, { ...neighbor });
  const writes = [];
  const mock = await mockDevice(t, ({ method, path, body, operationKey }) => {
    if (method === "DELETE" && path === route && documents.get(target)?.status === "ready") {
      const immediate = outcome === "legacy";
      if (immediate) documents.delete(target);
      else documents.get(target).status = "deleting";
      writes.push({ key: operationKey, body });
      return immediate ? { body: { ok: true } } : { status: 202, body: receipt };
    }
    if (method === "GET" && path === lookup && writes.length) return { body: {
      operation_id: receipt.operation_id, status: "completed", http_status: 202, response: receipt,
    } };
    if (method === "GET" && path === jobPath && documents.get(target)?.status === "deleting") {
      const failed = outcome === "failed";
      if (failed) documents.get(target).status = "delete_failed";
      else documents.delete(target);
      return { body: {
        ...receipt, document_id: failed ? target : null, status: outcome, progress: failed ? 0.5 : 1,
        attempts: 1, error: failed ? "Synthetic cleanup failed" : null, started_at: expires, finished_at: expires,
      } };
    }
    return { status: 404 };
  });
  const { home, calls } = mock;

  const journal = () => readFile(join(home, "personal-operations.json"), "utf8");
  async function run(args, exit = 0) {
    const result = await mock.run("document", "delete", target, "--operation-key", key, "--json", ...args);
    assert.doesNotMatch(result.stdout + result.stderr, sensitive);
    assert.equal(result.code, exit, result.stdout);
    const output = JSON.parse(result.stdout);
    assert.equal(output.schema, "aimkb.cli.v1");
    assert.equal(output.ok, exit === 0);
    assert.deepEqual(documents.get(control), neighbor);
    if (exit === 2) {
      assert.equal(output.error.code, "INVALID_ARGUMENT");
      await assert.rejects(journal(), { code: "ENOENT" });
    } else {
      assert.deepEqual(writes, [{ key, body: null }]);
      const raw = await journal();
      assert.doesNotMatch(raw, sensitive);
      assert.doesNotMatch(raw, /合成目标17|合成对照17/);
      const { entries } = JSON.parse(raw);
      assert.equal(entries.length, 1);
      assert.equal(entries[0].operation, "document.delete");
      assert.equal(entries[0].key, key);
      assert.equal(entries[0].completed, true);
    }
    return output.ok ? output.data : output.error;
  }
  return { run, calls, documents };
}

const approved = ["--source", source, "--yes"];

test("device delete requires both explicit source and confirmation even for JSON or --wait", async t => {
  const { run, calls, documents } = await fixture(t);
  await run(["--source", source], 2);
  await run(["--source", source, "--wait"], 2);
  await run(["--yes"], 2);
  assert.equal(documents.get(target).status, "ready");
  assert.equal(calls.filter(([method]) => method === "DELETE").length, 0);
});

test("device delete preserves the original 202 and recovers by key without another DELETE", async t => {
  const { run, calls, documents } = await fixture(t);
  const expected = { ...receipt, operationKey: key };
  assert.deepEqual(await run(approved), expected);
  assert.deepEqual(await run(approved), expected);
  assert.equal(documents.get(target).status, "deleting");
  assert.deepEqual(calls, [...submit, ...identity, ["GET", lookup, true]]);
});

test("device delete --wait tracks the exact job when cleanup clears document_id", async t => {
  const { run, calls, documents } = await fixture(t);
  const data = await run([...approved, "--wait", "--timeout", "5000"]);
  for (const [field, value] of Object.entries(receipt)) assert.equal(data[field], value);
  assert.equal(data.operationKey, key);
  assert.equal(data.accepted, true);
  assert.equal(data.jobFinished, true);
  assert.equal(data.job.id, receipt.id);
  assert.equal(data.job.status, "succeeded");
  assert.equal(data.job.document_id, null);
  assert.deepEqual([...documents.keys()], [control]);
  assert.deepEqual(calls, [...submit, ["GET", jobPath, true]]);
});

test("device cleanup failure retains acceptance and never deletes the control document", async t => {
  const { run, calls, documents } = await fixture(t, "failed");
  const error = await run([...approved, "--wait"], 31);
  assert.equal(error.code, "PROCESSING_FAILED");
  assert.equal(error.details.accepted, true);
  assert.equal(error.details.jobId, receipt.id);
  assert.equal(error.details.operationKey, key);
  assert.equal(documents.get(target).status, "delete_failed");
  assert.deepEqual(calls, [...submit, ["GET", jobPath, true]]);
});

test("device delete keeps the older SDK ok response without inventing a job", async t => {
  const { run, calls, documents } = await fixture(t, "legacy");
  assert.deepEqual(await run([...approved, "--wait"]), { ok: true, operationKey: key });
  assert.deepEqual([...documents.keys()], [control]);
  assert.deepEqual(calls, submit);
});
