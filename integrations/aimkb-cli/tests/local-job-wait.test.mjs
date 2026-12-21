import assert from "node:assert/strict";
import { approveDelete, deleteReads } from "./support/local-write.mjs";
import test from "node:test";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import { fixture, text, document, preflight } from "./support/local-write.mjs";

const jobId = "J3", sourceId = "S_1", documentId = "D-2";
const docs = "/api/v1/sources/S_1/documents";
const jobUrl = "/api/v1/jobs/J3", documentUrl = docs + "/D-2";
const job = {
  id: jobId, source_id: sourceId, document_id: documentId, type: "process_document",
  status: "succeeded", progress: 1, attempts: 1, error: null,
  created_at: "2026-12-15T01:00:00Z", started_at: null, finished_at: null,
};
const doc = {
  id: documentId, source_id: sourceId, status: "ready", has_publication: true,
  filename: "virtual.txt", content_type: "text/plain", size_bytes: 7, progress: 100,
  chunk_count: 1, event_count: 1, token_usage: 0, error: null, created_at: job.created_at, updated_at: job.created_at,
};
const upload = { operation: "documents.upload", sourceId, file: new File(["virtual"], doc.filename) };
const reprocess = { operation: "documents.reprocess", ...document };
const remove = { operation: "documents.delete", ...document };
const options = { operationKey: "synthetic-tracking", wait: true, timeoutMs: 1500, intervalMs: 5, approveDelete };
const receipt = { id: documentId, source_id: sourceId, job_id: jobId };
const deleted = { ...job, type: "delete_document", document_id: null };
const mutationCount = client => client.calls.filter(([method]) => method !== "GET").length;

async function setup(body, reads, status = 201) {
  return fixture({ respond({ method, path }) {
    if (method !== "GET") return Response.json(body, { status });
    if (status === 200 && path === documentUrl) return Response.json(doc);
    if (status === 202 && path === documentUrl) return;
    if (path !== jobUrl && path !== documentUrl) return;
    const next = reads.shift();
    if (typeof next === "number") return Response.json({}, { status: next });
    return next ? Response.json(next) : Response.json({}, { status: 500 });
  } });
}

for (const [request, response, status, expectedMethod, url, final] of [
  [text, receipt, 201, "POST", docs + "/ingest", job],
  [upload, receipt, 201, "POST", docs, job],
  [reprocess, { ...job, status: "queued" }, 200, "POST", documentUrl + "/reprocess", job],
  [remove, { ...deleted, status: "queued", document_id: documentId }, 202, "DELETE", documentUrl, deleted],
]) {
  test(request.operation + " separates a confirmed receipt from the observed job, including replay", async () => {
    const client = await setup(response, [{ ...final, status: "queued", document_id: documentId }, final, final], status);
    const initial = await client.write(request, { operationKey: options.operationKey, approveDelete });
    assert.equal(initial.outcome, "confirmed");
    assert.equal(initial.accepted, true);
    assert.equal(initial.jobFinished, null);
    assert.equal(initial.knowledgeAvailable, null);
    assert.ok(initial.checks.some(command => command.includes("job get J3")));
    const checks = request === upload ? [...preflight, ["GET", "/api/v1/system/capabilities", false]] : preflight;
    const review = request === reprocess ? [["GET", documentUrl, true]] : request === remove ? [["GET", docs, true]] : [];
    const before = request === remove ? deleteReads : review;
    assert.deepEqual(client.calls, [...checks, ...before, [expectedMethod, url, true]]);
    const result = await client.write(request, options);
    assert.equal(result.jobFinished, true);
    assert.equal(result.job.status, "succeeded");
    assert.equal(result.documentId, documentId);
    assert.equal(result.knowledgeAvailable, request === reprocess ? true : null);
    assert.equal((await client.write(request, options)).job.status, "succeeded");
    assert.deepEqual(client.calls.slice(checks.length + before.length + 1), [
      ...checks, ["GET", jobUrl, true], ["GET", jobUrl, true], ...review, ...checks, ["GET", jobUrl, true], ...review,
    ]);
    const { sourceName, filename, cleanupStatus, deletionVerified, ...journalView } = initial;
    assert.deepEqual(await client.inspect(options.operationKey), journalView);
    const raw = await readFile(join(client.home, "local-operations.json"), "utf8");
    assert.doesNotMatch(raw, /虚拟内容|synthetic\.local|virtual\.txt|succeeded|Bearer|jobFinished/);
  });
}

test("only a document ID polls exactly that document and never adopts a different job", async () => {
  const client = await setup({ ...receipt, job_id: null }, [
    { ...doc, status: "pending", job_id: "other" }, { ...doc, status: "loading" },
    { ...doc, status: "extracting" }, doc,
  ]);
  const result = await client.write(text, options);
  assert.equal(result.jobId, undefined);
  assert.equal(result.jobFinished, null);
  assert.equal(result.document.status, "ready");
  assert.equal(result.knowledgeAvailable, true);
  assert.deepEqual(client.calls.slice(4), Array.from({ length: 4 }, () => ["GET", documentUrl, true]));
});

for (const [name, data, expected] of [
  ["ready but unpublished", { ...doc, has_publication: false }, false],
  ["legacy ready with no publication flag", { ...doc, has_publication: undefined }, null],
  ["paused with a former publication", { ...doc, status: "paused" }, null],
]) {
  test(name + " cannot imply new searchable knowledge", async () => {
    const client = await setup({ ...receipt, job_id: null }, [data]);
    const result = await client.write(upload, options);
    assert.equal(result.knowledgeAvailable, expected);
    assert.equal(result.jobFinished, null);
    assert.equal(result.document.status, data.status);
    assert.deepEqual(client.calls.slice(5), [["GET", documentUrl, true]]);
  });
}

for (const [name, response, exit, code] of [
  ["forbidden", 403, 21, "PERMISSION_DENIED"], ["missing", 404, 30, "RESOURCE_NOT_FOUND"],
  ["other document", { ...job, document_id: "other" }, 70, "INVALID_RESPONSE"],
  ["other source", { ...job, source_id: "other" }, 70, "INVALID_RESPONSE"],
  ["unknown state", { ...job, status: "retry_later" }, 70, "INVALID_RESPONSE"],
  ["job failed", { ...job, status: "failed" }, 31, "PROCESSING_FAILED"],
]) {
  test(name + " retains acceptance and only GETs the same job on a later attempt", async () => {
    const client = await setup(receipt, [response, job]);
    await assert.rejects(client.write(text, options), error => {
      assert.equal(error.code, code);
      assert.equal(error.exitCode, exit);
      assert.equal(error.metadata.details.accepted, true);
      assert.equal(error.metadata.details.operationKey, options.operationKey);
      assert.equal(error.metadata.details.jobId, jobId);
      assert.match(error.hint, /document status D-2 --source S_1/);
      return true;
    });
    assert.equal((await client.inspect(options.operationKey)).outcome, "confirmed");
    assert.equal((await client.write(text, options)).job.status, "succeeded");
    assert.equal(mutationCount(client), 1);
    assert.equal(client.calls.filter(([, path]) => path === jobUrl).length, 2);
  });
}

test("deletion 404 cannot establish success and points to the source document list", async () => {
  const client = await setup({ ...deleted, status: "queued", document_id: documentId }, [404], 202);
  await assert.rejects(client.write(remove, options), error => {
    assert.equal(error.exitCode, 30);
    assert.equal(error.metadata.details.accepted, true);
    assert.equal(error.metadata.details.jobFinished, null);
    assert.match(error.hint, /document list --source S_1/);
    return true;
  });
  assert.equal(mutationCount(client), 1);
});

test("no job ID: a failed or mismatched document is not a successful task", async () => {
  for (const [body, exitCode] of [[{ ...doc, status: "failed" }, 31], [{ ...doc, id: "other" }, 70], [404, 30]]) {
    const client = await setup({ ...receipt, job_id: null }, [body]);
    await assert.rejects(client.write(text, options), { exitCode });
    assert.deepEqual(client.calls.slice(4), [["GET", documentUrl, true]]);
  }
});

test("wait timeout leaves the operation confirmed; bad timer values fail before submission", async () => {
  const client = await setup(receipt, [{ ...job, status: "running" }, job]);
  await assert.rejects(client.write(text, { ...options, intervalMs: 0 }), { exitCode: 2 });
  assert.deepEqual(client.calls, []);
  await assert.rejects(client.write(text, { ...options, timeoutMs: 100, intervalMs: 2000 }), error => {
    assert.equal(error.exitCode, 10);
    assert.equal(error.metadata.details.accepted, true);
    assert.equal(error.metadata.details.status, "running");
    return true;
  });
  assert.equal((await client.write(text, options)).jobFinished, true);
  assert.equal(mutationCount(client), 1);
});
