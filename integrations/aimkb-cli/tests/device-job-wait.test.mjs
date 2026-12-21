import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import { mockDevice, api, expires, identity } from "./support/device.mjs";

const docs = api + "/sources/A/documents";
const jobPath = api + "/jobs/J";
const key = "synthetic-wait-key";
const content = "private-synthetic-body";
const sensitive = /private-synthetic-body|mock-sag-only|synthetic-session|authorization:|bearer /i;
const document = {
  id: "D", source_id: "A", operation_id: "O", filename: "text.txt", content_type: "text/plain",
  size_bytes: content.length, status: "pending", chunk_count: 0, event_count: 0, progress: 0,
  token_usage: 0, error: null, created_at: expires, updated_at: expires,
};
const job = {
  id: "J", type: "process_document", status: "running", source_id: "A", document_id: "D",
  progress: 0.5, attempts: 1, error: null, created_at: expires, started_at: expires, finished_at: null,
};
const lookupJob = ["GET", jobPath, true];

async function ingest(t, receipt, reads, respond, exit = 0) {
  const mock = await mockDevice(t, ({ method, path, body }) => {
    if (method === "POST" && path === docs + "/ingest" && body?.text === content) {
      return { status: 201, body: receipt };
    }
    return respond(path) ?? { status: 404 };
  });
  const { home, calls } = mock;
  const result = await mock.run("document", "ingest", "--source", "A", "--text", content,
    "--operation-key", key, "--wait", "--timeout", "5000", "--json");
  assert.doesNotMatch(result.stdout + result.stderr, sensitive);
  const output = JSON.parse(result.stdout);
  assert.equal(output.schema, "aimkb.cli.v1");
  assert.equal(result.code, exit, output.error?.message);
  assert.equal(output.ok, exit === 0);
  assert.deepEqual(calls, [
    ...identity,
    ["POST", docs + "/ingest", true], ...reads,
  ]);
  // A failed follow-up read must not reopen a confirmed submission.
  const journal = await readFile(join(home, "personal-operations.json"), "utf8");
  assert.doesNotMatch(journal, sensitive);
  const { entries } = JSON.parse(journal);
  assert.equal(entries.length, 1);
  assert.equal(entries[0].key, key);
  assert.equal(entries[0].completed, true);
  if (exit !== 0) return output.error;
  const data = output.data;
  assert.equal(data.accepted, true);
  assert.equal(data.operationKey, key);
  for (const [field, original] of Object.entries(receipt)) assert.equal(data[field], original);
  return data;
}

test("device ingest --wait polls the accepted job, preserving the original document receipt", async t => {
  let count = 0;
  const result = await ingest(t, { ...document, job_id: "J" }, [lookupJob, lookupJob], path => {
    if (path === jobPath) return { body: ++count === 1 ? job
      : { ...job, status: "succeeded", progress: 1, finished_at: expires } };
  });
  assert.equal(result.job.id, "J");
  assert.equal(result.job.status, "succeeded");
  assert.equal(result.knowledgeAvailable, null);
});

test("device ingest --wait without a job ID consults only the original document", async t => {
  const target = docs + "/D";
  const result = await ingest(t, document, [["GET", target, true]], path => {
    if (path === target) return { body: {
      ...document, status: "ready", has_publication: true, progress: 100, chunk_count: 1, event_count: 1,
    } };
  });
  assert.equal(result.document.status, "ready");
  assert.equal(result.knowledgeAvailable, true);
  assert.equal(result.job ?? result.job_id ?? result.jobId ?? null, null);
});

test("device ingest --wait preserves acceptance and suggests a document check on job 403", async t => {
  const error = await ingest(t, { ...document, job_id: "J" }, [lookupJob], path => {
    if (path === jobPath) return { status: 403, body: { error: { code: "forbidden", message: "No job access" } } };
  }, 21);
  assert.equal(error.code, "PERMISSION_DENIED");
  assert.equal(error.details.accepted, true);
  assert.equal(error.details.operationKey, key);
  assert.match(JSON.stringify(error), /document (?:get|status) D --source A/);
});
