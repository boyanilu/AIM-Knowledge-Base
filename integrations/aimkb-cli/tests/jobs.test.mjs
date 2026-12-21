import assert from "node:assert/strict";
import test from "node:test";
import { mockSag } from "./support/mock-sag.mjs";

const job = {
  id: "J3", type: "process_document", source_id: "S_1", document_id: "D-2",
  progress: 0.45, attempts: 1, error: null, created_at: "2026-12-15T10:00:00Z",
  started_at: null, finished_at: null,
};
const path = "/api/v1/jobs/J3";
const wait = ["job", "wait", "J3", "--interval", "8", "--timeout", "3000"];
const get = ["job", "get", "J3"];

function parse(result, exit = 0, code) {
  assert.doesNotMatch(result.stdout + result.stderr, /mock-sag-only|Bearer |authorization:/i);
  const envelope = JSON.parse(result.stdout);
  assert.equal(envelope.schema, "aimkb.cli.v1");
  assert.equal(result.code, exit, envelope.error?.message);
  assert.equal(envelope.ok, !exit);
  assert.equal(envelope.error?.code, code);
  return exit ? envelope.error : envelope.data;
}

async function sequence(t, states, config) {
  const calls = [];
  const mock = await mockSag(t, (request, authenticated) => {
    calls.push([request.method, request.path, authenticated]);
    const step = states.shift();
    if (typeof step === "string") return { body: { ...job, status: step } };
    return step ?? { status: 500 };
  }, config);
  return {
    run: mock.run,
    check(count, endpoint = path) {
      assert.deepEqual(calls, Array.from({ length: count }, () => ["GET", endpoint, true]));
    },
  };
}

test("local get is one authenticated GET, preserving the job and distinguishing acceptance", async t => {
  const { run, check } = await sequence(t, ["running", "queued"]);
  const data = parse(await run(...get, "--json"));
  assert.deepEqual(data, { ...job, status: "running", accepted: true, jobFinished: false, knowledgeAvailable: null });
  const output = await run(...get);
  assert.equal(output.code, 0);
  assert.match(output.stdout, /accepted.*J3.*queued.*45%.*in progress.*unverified/is);
  check(2);
});

test("local wait follows queued -> running -> succeeded, never guesses availability", async t => {
  const { run, check } = await sequence(t, ["queued", "running", "succeeded", "succeeded"], { basePath: "/demo/api/v1" });
  const data = parse(await run(...wait, "--json"));
  assert.equal(data.status, "succeeded");
  assert.equal(data.jobFinished, true);
  assert.equal(data.knowledgeAvailable, null);
  const output = await run(...wait);
  assert.equal(output.code, 0);
  assert.match(output.stdout, /accepted.*succeeded.*finished.*unverified/is);
  check(4, "/demo/api/v1/jobs/J3");
});

test("client-v1 retains prefixed get and wait with no discovery requests", async t => {
  const base = "/demo/client/v1/api";
  const { run, check } = await sequence(t, ["running", "queued", "succeeded"],
    { profile: { apiBasePath: base, authMode: "device" } });
  assert.equal(parse(await run(...get, "--json")).status, "running");
  assert.equal(parse(await run(...wait, "--json")).status, "succeeded");
  check(3, base + "/jobs/J3");
});

test("paused stops normally, failed is inspectable by get and raises exit 31 on wait", async t => {
  const { run, check } = await sequence(t, ["queued", "paused", "failed", "failed", "paused"]);
  const paused = parse(await run(...wait, "--json"));
  assert.equal(paused.status, "paused");
  assert.equal(paused.jobFinished, false);
  assert.equal(parse(await run(...get, "--json")).status, "failed");
  const failed = parse(await run(...wait, "--json"), 31, "PROCESSING_FAILED");
  assert.equal(failed.details.accepted, true);
  assert.equal(failed.details.job.status, "failed");
  assert.equal(failed.details.jobFinished, true);
  assert.equal(failed.details.knowledgeAvailable, null);
  assert.match((await run(...wait)).stdout, /paused.*waiting stopped/is);
  check(5);
});

test("job-only responses permit null resource IDs, including a completed deletion", async t => {
  const { run, check } = await sequence(t, [
    { body: { ...job, type: "delete_document", status: "succeeded", document_id: null } },
    { body: { ...job, type: "reset_embeddings", status: "queued", source_id: null, document_id: null } },
  ]);
  assert.equal(parse(await run(...wait, "--json")).document_id, null);
  assert.equal(parse(await run(...get, "--json")).source_id, null);
  check(2);
});

for (const [status, code, exit] of [[401, "AUTH_REQUIRED", 20], [403, "PERMISSION_DENIED", 21], [404, "RESOURCE_NOT_FOUND", 30]]) {
  test("standalone HTTP " + status + " does not assert submission or retry", async t => {
    const { run, check } = await sequence(t, [{ status, body: { error: { message: "Bearer mock-sag-only" } } }]);
    const err = parse(await run(...wait, "--json"), exit, code);
    assert.equal(err.status, status);
    assert.equal(err.details.accepted, null);
    assert.equal(err.details.jobId, "J3");
    check(1);
  });
}

test("unknown enum, mismatched ID and invalid response stop before another poll", async t => {
  const { run, check } = await sequence(t, ["future_state", { body: { ...job, status: "queued", id: "other" } }, { body: {} }]);
  for (let i = 0; i < 3; i++) {
    const error = parse(await run(...wait, "--json"), 70, "INVALID_RESPONSE");
    assert.equal(error.details.status, "unknown");
    assert.equal(error.details.jobFinished, null);
  }
  check(3);
});

test("a permission loss after the first poll retains evidence and a document check", async t => {
  const { run, check } = await sequence(t, ["running", { status: 403 }]);
  const err = parse(await run(...wait, "--json"), 21, "PERMISSION_DENIED");
  assert.equal(err.details.accepted, true);
  assert.equal(err.details.status, "running");
  assert.match(err.hint, /document status D-2 --source S_1/);
  check(2);
});

test("profile deadline bounds a long sleep, caller deadline bounds stalled response bodies", async t => {
  const times = { connectionMs: 10000, retrievalMs: 10000, uploadMs: 10000, jobWaitMs: 600 };
  const { run, check } = await sequence(t, ["running", { stall: true }], { profile: { timeouts: times } });
  const first = parse(await run("job", "wait", "J3", "--interval", "8000", "--json"), 10, "REQUEST_TIMEOUT");
  assert.equal(first.details.job.status, "running");
  const second = parse(await run("job", "wait", "J3", "--timeout", "600", "--json"), 10, "REQUEST_TIMEOUT");
  assert.equal(second.details.accepted, null);
  check(2);
});

for (const [signal, step] of [["SIGINT", "running"], ["SIGTERM", { stall: true }]]) {
  test(signal + " cancels the active wait with no more GETs", async t => {
    // Emit the CLI's native cancellation event in the child only, including on Windows.
    const preload = "const send=globalThis.fetch;globalThis.fetch=async(...args)=>{const response=await send(...args);" +
      "setTimeout(()=>process.emit('" + signal + "'),60);return response;};";
    const { run, check } = await sequence(t, [step], {
      nodeArgs: ["--import", "data:text/javascript," + encodeURIComponent(preload)],
    });
    const error = parse(await run("job", "wait", "J3", "--interval", "5000", "--json"), 130, "REQUEST_CANCELLED");
    assert.equal(error.details.jobId, "J3");
    if (typeof step === "string") assert.equal(error.details.status, "running");
    check(1);
  });
}

test("path traversal, invalid identifiers and invalid timer ranges fail without requests", async t => {
  const { run, check } = await sequence(t, []);
  for (const args of [
    ["get", ".."], ["get", " "], ["wait", "A/B"], ["wait", "J3", "--timeout", "0"],
    ["wait", "J3", "--interval", "1.5"], ["wait", "J3", "--interval", "2147483648"],
  ]) parse(await run("job", ...args, "--json"), 2, "INVALID_ARGUMENT");
  check(0);
});
