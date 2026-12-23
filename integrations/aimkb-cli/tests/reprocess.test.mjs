import assert from "node:assert/strict";
import { randomBytes } from "node:crypto";
import test from "node:test";
import { mockAimLocal, json, preflight, source, detail } from "./support/aim-local.mjs";

const key = "test-reprocess-016";
const doc = {
  id: "doc_16", source_id: source.id, status: "ready", progress: 100, has_publication: true,
  filename: "模拟文档.md", content_type: "text/markdown", size_bytes: 10, chunk_count: 1, event_count: 1,
  token_usage: 0, error: null, created_at: source.created_at, updated_at: source.updated_at,
};
const job = {
  id: "job_16", source_id: source.id, document_id: doc.id, status: "queued", type: "process_document",
  progress: 0, attempts: 0, error: null, created_at: source.created_at, started_at: null, finished_at: null,
};
const docs = detail + "/documents";
const target = docs + "/" + doc.id;
const route = target + "/reprocess";
const lookup = "/api/v1/jobs/" + job.id;
const delivered = { ...job, status: "succeeded", progress: 1, attempts: 1, finished_at: source.updated_at };
const issued = randomBytes(32).toString("base64url");
const base = ["document", "reprocess", doc.id, "--source", source.id];

async function setup(t, respond, cancelAfter) {
  const mock = await mockAimLocal(t, req => {
    const custom = respond?.(req);
    if (custom) return custom;
    if (req.method === "POST" && req.path === route) return { body: { ...job, extra: issued } };
    if (req.method === "GET" && req.path === target) return { body: doc };
    if (req.method === "GET" && req.path === lookup) return { body: delivered };
  }, 5000, 3000, cancelAfter);
  function privateCheck(value) {
    assert.equal(value.includes(issued), false, "Sensitive confirmation leaked");
    assert.doesNotMatch(value, /confirmation_token|simulated\.local|Bearer |mock-sag-only|private-response/i);
  }
  async function run(...args) {
    const result = await mock.run(...args);
    privateCheck(result.stdout + result.stderr);
    return result;
  }
  const submit = (...args) => run(...base, "--operation-key", key, "--json", ...args);
  const inspect = async () => {
    privateCheck(await mock.journal());
    return json(await run("operation", "get", key, "--json"));
  };
  return { ...mock, run, submit, inspect };
}

test("temporary ingest -> reprocess -> replay --wait -> document status only submits once", async t => {
  let polls = 0;
  const { run, submit, inspect, paths, writes } = await setup(t, req => {
    if (req.path === docs + "/ingest") return { status: 201, body: { ...doc, status: "pending", job_id: "earlier" } };
    if (req.path === lookup && !polls++) return { body: { ...job, status: "running", progress: 0.6 } };
  });
  const created = json(await run("document", "ingest", "--source", source.id, "--text", "合成文本 16", "--json"));
  assert.equal(created.documentId, doc.id);
  const start = paths().length;
  const saved = json(await submit());
  assert.equal(saved.accepted, true);
  assert.equal(saved.outcome, "confirmed");
  assert.equal(saved.jobId, job.id);
  assert.equal(saved.documentId, created.documentId);
  assert.equal(saved.sourceId, created.sourceId);
  assert.equal(saved.type, job.type);
  assert.equal(saved.status, "queued");
  assert.equal(saved.knowledgeAvailable, null);
  const done = json(await submit("--wait", "--timeout", "6500"));
  assert.equal(done.job.status, "succeeded");
  assert.equal(done.jobFinished, true);
  assert.equal(done.document.status, "ready");
  assert.equal(done.knowledgeAvailable, true);
  assert.deepEqual(paths().slice(start), [...preflight, target, route, ...preflight, lookup, lookup, target]);
  assert.deepEqual(await inspect(), saved);
  const human = await run(...base, "--wait");
  assert.equal(human.code, 0);
  assert.match(human.stdout, /accepted.*doc_16.*job_16.*process_document.*succeeded.*ready.*published/is);
  assert.equal(json(await run("document", "status", doc.id, "--source", source.id, "--json")).document.status, "ready");
  assert.deepEqual(writes().slice(1), [{ method: "POST", path: route, body: null }]);
});

test("an active document can return its running job, never claim a new one", async t => {
  const { run, submit, writes } = await setup(t, req => {
    if (req.path === target) return { body: { ...doc, status: "extracting", job_id: "old" } };
    if (req.path === route) return { body: { ...job, status: "running", progress: 0.4, attempts: 1 } };
  });
  const saved = json(await submit());
  assert.equal(saved.jobId, job.id);
  assert.equal(saved.status, "running");
  assert.equal(saved.progress, 0.4);
  assert.equal(saved.knowledgeAvailable, null);
  const human = await run(...base);
  assert.match(human.stdout, /job_16.*running at submission/i);
  assert.doesNotMatch(human.stdout, /created|finished|not checked/i);
  assert.equal(writes().length, 1);
});

test("invalid targets, local confirmations and duplicate flags make zero requests", async t => {
  const { run, requests } = await setup(t);
  for (const args of [
    base.slice(0, 3), ["document", "reprocess", "  ", "--source", source.id],
    ["document", "reprocess", "../doc", "--source", source.id], [...base, "--source", "other"],
    [...base, "unexpected"], [...base, "--timeout", "0"],
    ...["", "made-up", issued].map(token => [...base, "--restart-confirmation", token]),
  ]) json(await run(...args, "--json"), 2, "INVALID_ARGUMENT");
  assert.deepEqual(requests, []);
});

for (const [name, response, exit, code] of [
  ["wrong source", { body: { ...doc, source_id: "other" } }, 70, "INVALID_RESPONSE"],
  ["wrong document", { body: { ...doc, id: "other" } }, 70, "INVALID_RESPONSE"],
  ["deleting", { body: { ...doc, status: "deleting" } }, 31, "DOCUMENT_NOT_READY"],
  ["delete failed", { body: { ...doc, status: "delete_failed" } }, 31, "DOCUMENT_NOT_READY"],
  ["permission denied", { status: 403, body: { error: { message: issued } } }, 21, "PERMISSION_DENIED"],
  ["missing", { status: 404 }, 30, "RESOURCE_NOT_FOUND"],
]) {
  test("document preflight rejects " + name + " without claiming or posting", async t => {
    const { submit, paths, journal } = await setup(t, req => req.path === target ? response : undefined);
    const error = json(await submit("--wait"), exit, code);
    assert.equal(error.details.submitted, false);
    assert.equal(error.details.stage, "document_check");
    assert.deepEqual(paths(), [...preflight, target]);
    await assert.rejects(journal(), { code: "ENOENT" });
  });
}

for (const reason of ["confirmation_expired", "confirmation_target_changed", "resume_input_unavailable"]) {
  test("restart challenge " + reason + " goes to the UI without a retry or saved secret", async t => {
    let held = false;
    const { run, submit, inspect, writes } = await setup(t, req => {
      if (req.path === target && held)
        return { body: { ...doc, status: "paused", processing_stage: "waiting_confirmation" } };
      if (req.path === route) {
        held = true;
        return { status: 409, body: { error: {
          code: "document_restart_required", message: issued, restart_reason: reason,
          ...(reason === "resume_input_unavailable" ? {} : { confirmation_token: issued }),
        } } };
      }
    });
    for (let attempt = 0; attempt < 2; attempt++) {
      const error = json(await submit("--wait", "--yes"), 31, "DOCUMENT_NOT_READY");
      assert.equal(error.problemCode, "document_restart_required");
      assert.equal(error.details.outcome, "failed");
      assert.equal(error.details.stage, reason === "resume_input_unavailable" ? reason : "restart_confirmation");
      assert.equal(error.details.accepted, false);
      assert.match(error.hint, /AIM-KB UI/);
      if (reason === "resume_input_unavailable") assert.match(error.hint, /restore the original file/i);
    }
    assert.equal((await inspect()).restartRequired, true);
    const fresh = json(await run(...base, "--operation-key", key + "-new", "--json"), 31, "DOCUMENT_NOT_READY");
    assert.equal(fresh.details.submitted, false);
    assert.deepEqual(writes(), [{ method: "POST", path: route, body: null }]);
  });
}

for (const [name, response, exit, code, outcome] of [
  ["forbidden", { status: 403, body: { error: { message: issued } } }, 21, "PERMISSION_DENIED", "failed"],
  ["generic conflict", { status: 409, body: { error: { code: "conflict", message: issued } } }, 31, "DOCUMENT_NOT_READY", "unknown"],
  ...[{ source_id: "other" }, { document_id: "other" }, { type: "delete_document" }, { status: "other" }].map(change =>
    ["wrong " + Object.keys(change)[0], { body: { ...job, ...change } }, 70, "INVALID_RESPONSE", "unknown"]),
]) {
  test("reprocess " + name + " cannot trigger another POST", async t => {
    const { submit, inspect, writes } = await setup(t, req => req.path === route ? response : undefined);
    const error = json(await submit("--wait"), exit, code);
    assert.equal(error.details.stage, "write");
    assert.equal(error.details.outcome, outcome);
    assert.equal(error.details.restartRequired, undefined);
    assert.equal((await inspect()).outcome, outcome);
    if (outcome === "unknown") json(await submit(), 11, "SERVICE_NOT_READY");
    else json(await submit(), exit, code);
    assert.equal(writes().length, 1);
  });
}

test("paused task awaiting confirmation stops tracking without accepting the previous publication", async t => {
  let checks = 0;
  const { submit, writes } = await setup(t, req => {
    if (req.path === target && checks++) return { body: { ...doc, status: "paused", processing_stage: "waiting_confirmation" } };
    if (req.path === lookup) return { body: { ...job, status: "paused", error: issued } };
  });
  const result = json(await submit("--wait"));
  assert.equal(result.job.status, "paused");
  assert.equal(result.restartRequired, true);
  assert.equal(result.jobFinished, false);
  assert.equal(result.knowledgeAvailable, null);
  assert.match(result.hint, /UI/);
  assert.equal(writes().length, 1);
});

test("failed processing keeps acceptance, the verified error stage and a single submission", async t => {
  const { submit, writes, inspect } = await setup(t, req => {
    if (req.path === target) return { body: { ...doc, status: "failed", error_stage: "extract", error_layer: "engine",
      error: issued, processed_images: issued, total_images: -1 } };
    if (req.path === lookup) return { body: { ...job, status: "failed", error: issued } };
  });
  const error = json(await submit("--wait"), 31, "PROCESSING_FAILED");
  assert.equal(error.details.stage, "job_wait");
  assert.equal(error.details.jobFinished, true);
  assert.equal(error.details.accepted, true);
  assert.equal(error.details.document.error_stage, "extract");
  assert.match(error.message, /extract/);
  assert.equal(error.details.document.error_layer, "engine");
  assert.equal(error.details.document.processed_images, undefined);
  assert.equal(error.details.document.total_images, undefined);
  assert.equal(error.details.knowledgeAvailable, null);
  assert.equal((await inspect()).outcome, "confirmed");
  assert.deepEqual(writes(), [{ method: "POST", path: route, body: { retry_from_checkpoint: true } }]);
});

test("image-only recovery preserves counts and replay never starts a fresh parse", async t => {
  const counts = { processed_images: 2, total_images: 2, reused_images: 1, failed_images: 0 };
  const { submit, run, writes } = await setup(t, req => {
    if (req.path === target) return { body: writes().length ? { ...doc, ...counts } :
      { ...doc, status: "failed", processing_stage: "image_indexing", processed_images: 1, failed_images: 1 } };
  });
  const result = json(await submit("--wait"));
  for (const [field, value] of Object.entries(counts)) assert.equal(result.document[field], value);
  const replay = await run(...base, "--operation-key", key, "--wait");
  assert.equal(replay.code, 0);
  assert.match(replay.stdout, /Images\s+2\/2.*reused 1.*failed 0/);
  assert.deepEqual(writes(), [{ method: "POST", path: route, body: { retry_images_only: true } }]);
});

test("a stale image retry rejected by the server cannot fall back to an unguarded POST", async t => {
  const { submit, run, writes } = await setup(t, req => {
    if (req.path === target) return { body: { ...doc, status: "failed", processing_stage: "image_indexing" } };
    if (req.path === route) return { status: 409, body: { error: { code: "conflict", message: issued } } };
  });
  json(await submit(), 31, "DOCUMENT_NOT_READY");
  json(await submit(), 11, "SERVICE_NOT_READY");
  json(await run(...base, "--operation-key", key + "-other", "--json"), 11, "SERVICE_NOT_READY");
  assert.deepEqual(writes(), [{ method: "POST", path: route, body: { retry_images_only: true } }]);
});

for (const [name, response, exit, code] of [
  ["wrong job type", { body: { ...delivered, type: "delete_document" } }, 70, "INVALID_RESPONSE"],
  ["job permission", { status: 403, body: { error: { message: issued } } }, 21, "PERMISSION_DENIED"],
  ["wait deadline", { body: { ...job, status: "running" } }, 10, "REQUEST_TIMEOUT"],
  ["cancel wait", { body: { ...job, status: "running" } }, 130, "REQUEST_CANCELLED"],
]) {
  test(name + " leaves the original reprocess receipt available", async t => {
    const { submit, inspect, writes, paths } = await setup(t, req => req.path === lookup ? response : undefined,
      name === "cancel wait" ? lookup : undefined);
    const error = json(await submit("--wait", "--timeout", name === "wait deadline" ? "500" : "3000"), exit, code);
    assert.equal(error.details.accepted, true);
    assert.equal(error.details.stage, "job_wait");
    assert.equal(error.details.jobId, job.id);
    assert.equal(paths().filter(path => path === lookup).length, 1);
    assert.equal((await inspect()).outcome, "confirmed");
    assert.equal(json(await submit()).jobId, job.id);
    assert.equal(writes().length, 1);
  });
}

test("cancellation during submission is unknown, never retried", async t => {
  const { submit, inspect, writes } = await setup(t, req => req.path === route ? { stall: true } : undefined, route);
  const error = json(await submit("--wait"), 130, "REQUEST_CANCELLED");
  assert.equal(error.details.outcome, "unknown");
  assert.equal((await inspect()).outcome, "unknown");
  json(await submit(), 11, "SERVICE_NOT_READY");
  assert.equal(writes().length, 1);
});

test("unable to review the final document keeps the completed task and stage", async t => {
  let checks = 0;
  const { submit, writes } = await setup(t, req => {
    if (req.path === target && checks++) return { status: 403, body: { error: { message: issued } } };
  });
  const error = json(await submit("--wait"), 21, "PERMISSION_DENIED");
  assert.equal(error.details.stage, "document_check");
  assert.equal(error.details.jobFinished, true);
  assert.equal(error.details.job.status, "succeeded");
  assert.equal(error.details.knowledgeAvailable, null);
  assert.equal(writes().length, 1);
});
