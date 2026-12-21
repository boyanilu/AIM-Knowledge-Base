import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import { mockAimLocal, preflight, json, source, detail } from "./support/aim-local.mjs";
import { fixture, document as internalTarget } from "./support/local-write.mjs";

const docs = detail + "/documents";
const id = "delete_017", control = "keep_017";
const target = docs + "/" + id;
const filename = "临时 合成文档 17.md";
const key = "stage17-single-delete";
const command = ["document", "delete", id, "--source", source.id];
const queued = {
  id: "cleanup_017", type: "delete_document", source_id: source.id, document_id: id,
  status: "queued", progress: 0, attempts: 0, error: null, created_at: source.created_at,
  started_at: null, finished_at: null,
};
const lookup = "/api/v1/jobs/" + queued.id;
const done = { ...queued, status: "succeeded", document_id: null, attempts: 1,
  progress: 1, started_at: source.created_at, finished_at: source.updated_at };
const makeDoc = docId => ({
  id: docId, source_id: source.id, status: "ready", progress: 100, has_publication: true,
  filename: docId === id ? filename : "对照文档 17.md", content_type: "text/markdown", size_bytes: 17,
  chunk_count: 1, event_count: 1, token_usage: 0, error: null,
  created_at: source.created_at, updated_at: source.updated_at,
});

// Every test has its own synthetic source, documents, profile and operation log.
async function setup(t, override, { empty = false, cancelAfter } = {}) {
  const records = new Map();
  if (!empty) for (const docId of [id, control]) records.set(docId, makeDoc(docId));
  let accepted = false;
  const mock = await mockAimLocal(t, request => {
    const { method, path } = request;
    const response = override?.(request, records, accepted);
    if (response) return response;
    if (method === "GET" && path === detail) return { body: source };
    if (method === "GET" && path === docs) return { body: [...records.values()] };
    if (method === "GET" && path === target) {
      const row = records.get(id);
      return row && !["deleting", "delete_failed"].includes(row.status) ? { body: row } : { status: 404 };
    }
    if (empty && method === "POST" && path === docs + "/ingest") {
      const row = makeDoc(records.size ? control : id);
      records.set(row.id, row);
      return { status: 201, body: row };
    }
    if (method === "DELETE" && path === target && records.has(id)) {
      accepted = true;
      records.get(id).status = "deleting";
      return { status: 202, body: { ...queued, extra: "private-response" } };
    }
    if (method === "GET" && path === lookup && accepted) {
      records.delete(id);
      return { body: done };
    }
    return { status: 404 };
  }, 5000, 3000, cancelAfter);
  const deletes = () => mock.writes().filter(r => r.method === "DELETE");
  const submit = (...args) => mock.run(...command, "--operation-key", key, "--yes", "--json", ...args);
  const inspect = async () => {
    const log = await mock.journal();
    assert.doesNotMatch(log, /临时|对照|模拟验收库|private-response|simulated\.local|mock-sag-only|Bearer/i);
    return json(await mock.run("operation", "get", key, "--json"));
  };
  t.after(() => {
    assert.deepEqual(records.get(control), makeDoc(control));
    for (const request of deletes()) assert.deepEqual(request, { method: "DELETE", path: target, body: null });
  });
  return { ...mock, deletes, submit, inspect, records };
}

test("ingest two temporary documents, accept one deletion, replay with --wait and verify the control", async t => {
  let polls = 0;
  const { run, submit, inspect, deletes, paths, records } = await setup(t, req => {
    if (req.path === lookup && !polls++) return { body: { ...queued, status: "running", progress: 0.3 } };
  }, { empty: true });
  for (const docId of [id, control]) {
    const created = json(await run("document", "ingest", "--source", source.id, "--text", "测试 " + docId, "--json"));
    assert.equal(created.documentId, docId);
  }
  const start = paths().length;
  const saved = json(await submit());
  assert.deepEqual(paths().slice(start), [...preflight, detail, docs, target, target]);
  assert.equal(saved.httpStatus, 202);
  assert.equal(saved.accepted, true);
  assert.equal(saved.sourceId, source.id);
  assert.equal(saved.documentId, id);
  assert.equal(saved.filename, filename);
  assert.equal(saved.sourceName, source.name);
  assert.equal(saved.jobId, queued.id);
  assert.equal(saved.cleanupStatus, "queued");
  assert.equal(saved.deletionVerified, null);
  assert.equal(records.get(id).status, "deleting");
  const result = json(await submit("--wait", "--timeout", "6000"));
  assert.equal(result.job.status, "succeeded");
  assert.equal(result.job.document_id, null);
  assert.equal(result.documentId, id);
  assert.equal(result.jobFinished, true);
  assert.equal(result.documentListed, false);
  assert.equal(result.deletionVerified, true);
  assert.equal(result.cleanupStatus, "succeeded");
  assert.deepEqual(paths().slice(-3), [lookup, lookup, docs]);
  assert.equal((await inspect()).jobId, queued.id);
  assert.deepEqual(json(await run("document", "list", "--source", source.id, "--json")), [makeDoc(control)]);
  const human = await run(...command, "--yes", "--wait");
  assert.equal(human.code, 0);
  assert.match(human.stdout, /cleanup_017.*succeeded.*Deletion verified/is);
  json(await run(...command, "--operation-key", key + "-other", "--yes", "--json"), 50, "CONFIG_CONFLICT");
  json(await run("document", "delete", control, "--source", source.id, "--operation-key", key, "--yes", "--json"),
    50, "CONFIG_CONFLICT");
  assert.equal(deletes().length, 1);
});

test("interactive refusal identifies the file and scope, sends no DELETE and leaves no journal", async () => {
  const local = await fixture();
  const input = { operation: "documents.delete", ...internalTarget };
  await assert.rejects(local.write(input), { code: "INVALID_ARGUMENT" });
  assert.deepEqual(local.calls, []);
  let prompt;
  const result = await local.write(input, { approveDelete: async message => { prompt = message; return false; } });
  assert.match(prompt, /one document.*virtual\.txt.*D-2.*Test source.*S_1.*derived knowledge.*other documents remain.*cannot be undone/i);
  assert.match(prompt, /current source version.*saved snapshots may retain copies/i);
  assert.deepEqual(result, { cancelled: true });
  assert.equal(local.calls.some(([method]) => method === "DELETE"), false);
  await assert.rejects(readFile(join(local.home, "local-operations.json")), { code: "ENOENT" });
});

test("non-interactive output, implicit or multiple targets cannot authorize deletion", async t => {
  const { run, requests, journal } = await setup(t);
  for (const args of [
    command, [...command, "--wait"], [...command.slice(0, 3), "--yes"],
    [...command, control, "--yes"], [...command, "--source", "other", "--yes"],
    ["document", "delete", " ", "--source", source.id, "--yes"],
    ["document", "delete", id, "--source", " ", "--yes"],
    ["document", "delete", "../bad", "--source", source.id, "--yes"],
    ["document", "delete", id + "," + control, "--source", source.id, "--yes"],
  ]) json(await run(...args, "--json"), 2, "INVALID_ARGUMENT");
  for (const args of [[], ["--output", "ndjson"], ["--quiet"]])
    assert.equal((await run(...command, ...args)).code, 2);
  assert.deepEqual(requests, []);
  await assert.rejects(journal(), { code: "ENOENT" });
});

for (const [name, path, response, exit, code] of [
  ["source mismatch", detail, { body: { ...source, id: "other" } }, 70, "INVALID_RESPONSE"],
  ["source denied", detail, { status: 403 }, 21, "PERMISSION_DENIED"],
  ["list denied", docs, { status: 403 }, 21, "PERMISSION_DENIED"],
  ["missing from list", docs, { body: [makeDoc(control)] }, 30, "RESOURCE_NOT_FOUND"],
  ["ambiguous list", docs, { body: [makeDoc(id), makeDoc(id)] }, 70, "INVALID_RESPONSE"],
  ["wrong list owner", docs, { body: [{ ...makeDoc(id), source_id: "other" }] }, 70, "INVALID_RESPONSE"],
  ["empty name", docs, { body: [{ ...makeDoc(id), filename: " " }] }, 70, "INVALID_RESPONSE"],
  ["deleting", docs, { body: [{ ...makeDoc(id), status: "deleting" }] }, 31, "DOCUMENT_NOT_READY"],
  ["delete failed", docs, { body: [{ ...makeDoc(id), status: "delete_failed" }] }, 31, "DOCUMENT_NOT_READY"],
  ["detail denied", target, { status: 403, body: { error: { message: "private-response" } } }, 21, "PERMISSION_DENIED"],
  ["wrong document", target, { body: makeDoc(control) }, 70, "INVALID_RESPONSE"],
  ["wrong source", target, { body: { ...makeDoc(id), source_id: "other" } }, 70, "INVALID_RESPONSE"],
  ["renamed during approval", target, { body: { ...makeDoc(id), filename: "changed" } }, 70, "INVALID_RESPONSE"],
]) {
  test("deletion preflight " + name + " results in zero deletes", async t => {
    const { submit, deletes, journal } = await setup(t, req => req.path === path ? response : undefined);
    const error = json(await submit(), exit, code);
    assert.equal(error.details.submitted, false);
    assert.equal(error.details.stage, "document_check");
    assert.equal(deletes().length, 0);
    await assert.rejects(journal(), { code: "ENOENT" });
  });
}

test("a never-started document can be verified immediately on a completed 202 with null document ID", async t => {
  const { submit, paths, deletes, records } = await setup(t, (req, rows) => {
    if (req.method === "DELETE") { rows.delete(id); return { status: 202, body: done }; }
  });
  records.get(id).status = "pending";
  const result = json(await submit());
  assert.equal(result.document_id, null);
  assert.equal(result.documentId, id);
  assert.equal(result.jobId, done.id);
  assert.equal(result.deletionVerified, true);
  assert.deepEqual(paths().slice(-2), [target, docs]);
  assert.equal(deletes().length, 1);
});

for (const [name, response, exit, code] of [
  ["connection loss", { stream: res => res.destroy() }, 10, "NETWORK_UNREACHABLE"],
  ["service failure", { status: 503 }, 11, "SERVICE_NOT_READY"],
  ["unexpected HTTP status", { status: 200, body: queued }, 70, "INVALID_RESPONSE"],
  ...[{ source_id: "other" }, { document_id: control }, { type: "process_document" },
    { document_id: null }, { status: "unknown" }].map(change =>
    ["wrong " + Object.keys(change)[0] + " " + Object.values(change)[0],
      { status: 202, body: { ...queued, ...change } }, 70, "INVALID_RESPONSE"]),
]) {
  test("unknown deletion result after " + name + " blocks same and replacement keys", async t => {
    const { submit, inspect, run, deletes } = await setup(t, req => req.method === "DELETE" ? response : undefined);
    const error = json(await submit("--wait"), exit, code);
    assert.equal(error.details.outcome, "unknown");
    assert.match(error.hint, /document list --source/);
    assert.equal((await inspect()).outcome, "unknown");
    json(await submit(), 11, "SERVICE_NOT_READY");
    json(await run(...command, "--operation-key", key + "-new", "--yes", "--json"), 11, "SERVICE_NOT_READY");
    assert.equal(deletes().length, 1);
  });
}

test("permission revoked on DELETE itself is a durable rejection, not a retry", async t => {
  const { submit, inspect, deletes } = await setup(t, req =>
    req.method === "DELETE" ? { status: 403, body: { error: { message: "private-response" } } } : undefined);
  for (let i = 0; i < 2; i++) json(await submit(), 21, "PERMISSION_DENIED");
  assert.equal((await inspect()).outcome, "failed");
  assert.equal(deletes().length, 1);
});

for (const [name, response, exit, code] of [
  ["job not found", { status: 404 }, 30, "RESOURCE_NOT_FOUND"],
  ["job denied", { status: 403 }, 21, "PERMISSION_DENIED"],
  ["wrong task type", { body: { ...queued, type: "process_document" } }, 70, "INVALID_RESPONSE"],
  ["null while running", { body: { ...queued, document_id: null } }, 70, "INVALID_RESPONSE"],
  ["wrong job owner", { body: { ...done, source_id: "other" } }, 70, "INVALID_RESPONSE"],
  ["wrong target", { body: { ...done, document_id: control } }, 70, "INVALID_RESPONSE"],
  ["deadline", { body: queued }, 10, "REQUEST_TIMEOUT"],
  ["cancelled", { body: queued }, 130, "REQUEST_CANCELLED"],
]) {
  test("cleanup " + name + " cannot establish deletion or trigger a second DELETE", async t => {
    const { submit, deletes, inspect } = await setup(t, req => req.path === lookup ? response : undefined,
      { cancelAfter: name === "cancelled" ? lookup : undefined });
    const error = json(await submit("--wait", "--timeout", name === "deadline" ? "600" : "4000"), exit, code);
    assert.equal(error.details.accepted, true);
    assert.equal(error.details.cleanupStatus, "unknown");
    assert.equal(error.details.deletionVerified, null);
    assert.equal(error.details.stage, "job_wait");
    assert.equal((await inspect()).outcome, "confirmed");
    assert.equal(json(await submit()).jobId, queued.id);
    assert.equal(deletes().length, 1);
  });
}

for (const [name, exit, code] of [
  ["failed job", 31, "PROCESSING_FAILED"], ["delete_failed row", 31, "PROCESSING_FAILED"],
  ["target still listed", 31, "DOCUMENT_NOT_READY"], ["list unavailable", 21, "PERMISSION_DENIED"],
  ["list deadline", 10, "REQUEST_TIMEOUT"],
]) {
  test("list verification handles " + name + " without claiming removal", async t => {
    const { submit, paths, deletes, inspect } = await setup(t, (req, rows, accepted) => {
      if (req.path === docs && accepted && name === "list unavailable") return { status: 403 };
      if (req.path === docs && accepted && name === "list deadline") return { stall: true };
      if (req.path !== lookup) return;
      if (name === "failed job" || name === "delete_failed row") rows.get(id).status = "delete_failed";
      if (name === "failed job") return { body: { ...queued, status: "failed", error: "private-response" } };
      return { body: done };
    });
    const error = json(await submit("--wait", "--timeout", name === "list deadline" ? "800" : "4000"), exit, code);
    assert.equal(error.details.stage, "document_list");
    assert.equal(error.details.accepted, true);
    assert.equal(error.details.jobFinished, true);
    assert.notEqual(error.details.deletionVerified, true);
    if (code === "PROCESSING_FAILED") {
      assert.equal(error.details.cleanupStatus, "failed");
      assert.equal(error.details.documentStatus, "delete_failed");
    }
    assert.deepEqual(paths().slice(-2), [lookup, docs]);
    assert.equal((await inspect()).outcome, "confirmed");
    assert.equal(json(await submit()).jobId, queued.id);
    assert.equal(deletes().length, 1);
  });
}
