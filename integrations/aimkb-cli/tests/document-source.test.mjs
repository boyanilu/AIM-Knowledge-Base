import assert from "node:assert/strict";
import test from "node:test";
import { mockSag } from "./support/mock-sag.mjs";

const dates = { created_at: "2026-12-01T00:00:00Z", updated_at: "2026-12-14T00:00:00Z" };
const A = {
  id: "A", name: "资料库甲", description: "Sample", source_type: "document", connector_kind: "file_upload",
  status: "active", document_count: 2, chunk_count: 9, event_count: 3, ...dates,
};
const B = { ...A, id: "B", name: "资料库乙" };
const retiring = [{ ...A, id: "C", name: "removing", status: "deleting" },
  { ...A, id: "D", name: "blocked", status: "delete_failed" }];
const failed = {
  id: "D1", source_id: "B", filename: "样本.md", content_type: "text/markdown", size_bytes: 350,
  job_id: "job1", status: "failed", has_publication: false, chunk_count: 3, event_count: 1, progress: 41,
  processing_stage: "extracting", processed_chunks: 3, total_chunks: 7, token_usage: 67,
  error: "Sample failure", error_layer: "extractor", error_stage: "events", parser_status: "ready", ...dates,
};
const ready = { ...failed, id: "D2", status: "ready", progress: 100, has_publication: true,
  processing_stage: null, processed_chunks: 7, error: null, error_layer: null, error_stage: null };
const base = "/api/v1";
const sources = "/sources";
const dsh = "/system/dsh";
const docs = id => sources + "/" + encodeURIComponent(id) + "/documents";
const get = path => ({ method: "GET", path, body: null });
const documentPaths = [sources, dsh, docs("B")];

function result(r, exit = 0, code) {
  assert.doesNotMatch(r.stdout + r.stderr, /mock-sag-only|private-value|Bearer |access_token|authorization/i);
  assert.equal(r.code, exit, (r.stdout + r.stderr).slice(0, 360));
  const parsed = JSON.parse(r.stdout);
  assert.equal(parsed.schema, "aimkb.cli.v1");
  assert.equal(parsed.ok, !exit);
  if (!exit) return parsed.data;
  assert.equal(parsed.error.code, code);
  assert.ok(!("data" in parsed));
  return parsed.error;
}

// All paths are compared in order, including the number of preflight reads.
// Unrecognized routes never silently return a successful document response.
async function setup(t, options = {}) {
  const prefix = options.profile?.apiBasePath ?? options.basePath ?? base;
  const state = {
    sources: { body: [A, B] },
    connector: { body: { defaultSourceId: "B", capabilities: ["sources.list", "documents.list", "documents.get"] } },
    documents: { body: [failed, ready] },
    detail: { body: failed },
  };
  const { run, requests } = await mockSag(t, ({ path, method }, authenticated) => {
    if (!authenticated || method !== "GET") return { status: 401 };
    if (path === prefix + sources) return state.sources;
    if (path === prefix + sources + "/B") return { body: B };
    if (path === prefix + dsh) return state.connector;
    if (path.endsWith("/documents")) return state.documents;
    if (path.includes("/documents/")) return state.detail;
    return { status: 404 };
  }, options);
  async function check(args, paths, exit, code) {
    const start = requests.length;
    const r = await run(...args, "--json");
    const value = result(r, exit, code);
    assert.deepEqual(requests.slice(start), paths.map(path => get(prefix + path)));
    return value;
  }
  return { state, check, run, requests };
}

test("source list keeps all visible rows and counters, never probes defaults", async t => {
  const { state, check } = await setup(t);
  state.sources.body = [A, ...retiring, { ...B, status: "paused" }];
  assert.deepEqual(await check(["source", "list"], [sources]), state.sources.body);
});

test("explicit ID takes precedence and needs only the direct document GET, including status", async t => {
  const { state, check } = await setup(t);
  state.sources = { status: 403 };
  state.connector = { body: { defaultSourceId: "A" } };
  const flags = ["--source", " B "];
  assert.deepEqual(await check(["document", "list", ...flags], [docs("B")]), [failed, ready]);
  assert.deepEqual(await check(["document", "get", ...flags, " D1 "], [docs("B") + "/D1"]), failed);
  assert.deepEqual(await check(["document", "status", "D1", ...flags], [docs("B") + "/D1"]),
    { mode: "document", document: failed, searchable: false });
  const totals = await check(["document", "status", ...flags], [docs("B")]);
  assert.equal(totals.mode, "source");
  assert.equal(totals.sourceId, "B");
  assert.equal(totals.total, 2);
  assert.equal(totals.statuses.failed, 1);
  assert.equal(totals.statuses.ready, 1);
});

test("explicit source and document IDs reject blanks and unsafe path segments before any request", async t => {
  const { check } = await setup(t);
  for (const args of [
    ["list", "--source", "  "], ["get", "D1", "--source="], ["status", "--source", ""],
    ["status", "D1", "--source", ".."], ["list", "--source", "A/B"], ["get", "  "], ["status", "."],
  ]) await check(["document", ...args], [], 2, "INVALID_ARGUMENT");
});

test("unknown and denied explicit IDs never try the default or another visible source", async t => {
  const { state, check } = await setup(t);
  state.documents = { status: 404 };
  await check(["document", "list", "--source", "missing"], [docs("missing")], 30, "RESOURCE_NOT_FOUND");
  state.detail = { status: 403 };
  await check(["document", "get", "D1", "--source", "A"], [docs("A") + "/D1"], 21, "PERMISSION_DENIED");
});

test("default selects a non-first source under a prefix and preserves document fields exactly", async t => {
  const { state, check } = await setup(t, { basePath: "/app/api/v1" });
  state.connector.body.defaultSourceId = " B ";
  assert.deepEqual(await check(["document", "list"], documentPaths), [failed, ready]);
  assert.deepEqual(await check(["document", "get", "D1"], [sources, dsh, docs("B") + "/D1"]), failed);
  state.detail = { body: ready };
  assert.deepEqual(await check(["document", "status", "D2"], [sources, dsh, docs("B") + "/D2"]),
    { mode: "document", document: ready, searchable: true });
});

test("status without a document reuses the SDK summary and does not invent a status endpoint", async t => {
  const { state, check } = await setup(t);
  const statuses = ["pending", "loading", "extracting", "pausing", "paused", "ready", "failed", "deleting", "delete_failed"];
  state.documents.body = statuses.map((status, i) => ({ ...failed, status, id: String(i) }));
  assert.deepEqual(await check(["document", "status"], documentPaths), {
    mode: "source", sourceId: "B", total: 9, statuses: Object.fromEntries(statuses.map(s => [s, 1])),
    searchable: false,
  });
  state.documents.body = [];
  assert.equal((await check(["document", "status"], documentPaths)).searchable, false);
  state.documents.body = [ready];
  assert.equal((await check(["document", "status"], documentPaths)).searchable, true);
});

test("single-source and global status account for all documents including new states", async t => {
  const { state, check } = await setup(t);
  const statuses = ["pending", "loading", "extracting", "pausing", "paused", "ready", "failed", "deleting", "delete_failed"];
  state.sources.body = [B];
  state.documents.body = [...statuses, "scheduled"].map((status, i) => ({ ...failed, status, id: String(i) }));
  const single = await check(["source", "status", "B"], [sources + "/B", docs("B")]);
  const all = await check(["source", "status"], [sources, docs("B")]);
  for (const { total, searchable, ...counts } of [single.documents, all.documents]) {
    assert.deepEqual(counts, Object.fromEntries([...statuses, "unknown"].map(status => [status, 1])));
    assert.equal(total, Object.values(counts).reduce((sum, value) => sum + value, 0));
    assert.notEqual(searchable, true);
  }
});

test("entity lookup keeps ordinary names on the existing route and slashes in the query", async t => {
  for (const basePath of ["/workspace/api/v1", "/client/v1/api"]) {
    const entity = { entity_id: "123", name: "CAD/CAM", type: "Tool", description: "", context: "Example",
      source_id: "B", source_name: "Source", match_type: "exact" };
    const { run, requests } = await mockSag(t, (_, signed) => signed ? { body: entity } : { status: 401 }, { basePath });
    assert.deepEqual(result(await run("get-entity", " CAD/CAM ", "--source", "B", "--json")), entity);
    assert.deepEqual(result(await run("get-entity", "CAD", "--source", "B", "--json")), entity);
    assert.deepEqual(requests, [
      get(basePath + "/sources/B/entities/context?name=CAD%2FCAM"),
      get(basePath + "/sources/B/entities/CAD/context"),
    ]);
  }
});

test("status keeps published text searchable during image failure without counting the job as ready", async t => {
  const { state, check } = await setup(t);
  const published = { ...failed, has_publication: true, processing_stage: "image_indexing",
    processed_images: 1, total_images: 2, failed_images: 1, reused_images: 0 };
  state.sources.body = [B];
  state.detail.body = published;
  state.documents.body = [published, { ...ready, has_publication: undefined }];
  const status = ["document", "status", "--source", "B"];
  assert.deepEqual(await check([...status, "D1"], [docs("B") + "/D1"]),
    { mode: "document", document: published, searchable: true });
  assert.equal((await check(status, [docs("B")])).searchable, true);
  const single = await check(["source", "status", "B"], [sources + "/B", docs("B")]);
  assert.equal(single.documents.searchable, true);
  const all = await check(["source", "status"], [sources, docs("B")]);
  assert.equal(all.searchableSources, 1);
  assert.equal(all.documents.failed, 1);
  assert.equal(all.documents.ready, 1);
  state.documents.body = [published, { ...ready, has_publication: false }];
  assert.equal((await check(status, [docs("B")])).searchable, false);
});

test("only without a default, use the one remaining readable library, including paused or error", async t => {
  const { state, check } = await setup(t);
  for (const [status, connector] of [
    ["active", { body: { defaultSourceId: null } }], ["paused", { body: {} }],
    ["error", { status: 404 }], ["active", { status: 405 }],
  ]) {
    state.sources.body = [...retiring, { ...B, status }];
    state.connector = connector;
    assert.deepEqual(await check(["document", "list"], documentPaths), [failed, ready]);
  }
});

test("multiple eligible libraries produce names and IDs in JSON and human mode with no document request", async t => {
  const { state, check, run, requests } = await setup(t);
  state.connector.body = { defaultSourceId: null };
  state.sources.body = [B, ...retiring, A].map(s => ({ ...s, description: "private-value" }));
  const error = await check(["document", "get", "D1"], [sources, dsh], 2, "INVALID_ARGUMENT");
  assert.deepEqual(error.details.candidates, [{ id: "B", name: B.name }, { id: "A", name: A.name }]);
  assert.match(error.message, /--source/);
  const text = await run("document", "status");
  assert.equal(text.code, 2);
  assert.match(text.stderr, /--source/);
  assert.match(text.stderr, /资料库乙 \(B\).*资料库甲 \(A\)/);
  assert.doesNotMatch(text.stderr, /removing|blocked|private-value/);
  assert.deepEqual(requests, [sources, dsh, sources, dsh].map(p => get(base + p)));
});

test("empty library set and deletion-only set stop after listing with actionable guidance", async t => {
  const { state, check } = await setup(t);
  for (const rows of [[], retiring]) {
    state.sources.body = rows;
    const error = await check(["document", "list"], [sources], 30, "RESOURCE_NOT_FOUND");
    assert.match(error.hint, /aimkb source list/);
  }
});

test("hidden, stale and deleting defaults block a switch to the only remaining source", async t => {
  const { state, check } = await setup(t);
  state.sources.body = [B, ...retiring];
  for (const id of ["private-value", "C", "D"]) {
    state.connector.body = { defaultSourceId: id };
    const error = await check(["document", "list"], [sources, dsh], 30, "RESOURCE_NOT_FOUND");
    assert.match(error.message, /default source/);
    assert.match(error.hint, /--source/);
  }
});

test("malformed defaults and invalid source rows are never silently interpreted as a unique source", async t => {
  const { state, check } = await setup(t);
  state.sources.body = [B];
  for (const id of [false, " ", "..", 2]) {
    state.connector.body = { defaultSourceId: id };
    await check(["document", "list"], [sources, dsh], 70, "INVALID_RESPONSE");
  }
  state.sources.body = [B, { ...A, id: " " }];
  await check(["document", "list"], [sources], 70, "INVALID_RESPONSE");
});

for (const [status, exit, code] of [[401, 20, "AUTH_REQUIRED"], [403, 21, "PERMISSION_DENIED"]]) {
  test("HTTP " + status + " at each step stops immediately without changing the target", async t => {
    const { state, check } = await setup(t);
    const args = ["document", "list"];
    state.sources = { status };
    await check(args, [sources], exit, code);
    state.sources = { body: [B] };
    state.connector = { status, body: { detail: "private-value" } };
    await check(args, [sources, dsh], exit, code);
    state.connector = { body: { defaultSourceId: "B" } };
    state.documents = { status };
    await check(args, documentPaths, exit, code);
  });
}

test("default probe failures, timeouts and a vanished document do not change sources", async t => {
  const profile = { timeouts: { connectionMs: 600, retrievalMs: 1000, uploadMs: 2000, jobWaitMs: 2000 } };
  const { state, check } = await setup(t, { profile });
  state.sources.body = [B];
  state.connector = { status: 503 };
  await check(["document", "list"], [sources, dsh], 11, "SERVICE_NOT_READY");
  state.connector = { stall: true };
  await check(["document", "list"], [sources, dsh], 10, "REQUEST_TIMEOUT");
  state.connector = { body: { defaultSourceId: "B" } };
  state.detail = { status: 404 };
  await check(["document", "get", "D1"], [sources, dsh, docs("B") + "/D1"], 30, "RESOURCE_NOT_FOUND");
});

test("client-v1 does not probe system routes and uses only the selected API prefix", async t => {
  const profile = { apiBasePath: "/app/client/v1/api", authMode: "device" };
  const { state, check } = await setup(t, { profile });
  await check(["document", "list"], [sources], 2, "INVALID_ARGUMENT");
  state.sources.body = [B];
  assert.deepEqual(await check(["document", "get", "D1"], [sources, docs("B") + "/D1"]), failed);
  assert.deepEqual(await check(["document", "list", "--source", "B"], [docs("B")]), [failed, ready]);
});

test("missing --source never triggers automatic selection or a request for any document write", async t => {
  const { check } = await setup(t);
  for (const args of [["upload", "virtual.md"], ["ingest", "--text", "sample"],
    ...["reprocess", "pause", "resume", "delete"].map(action => [action, "D1"])]) {
    await check(["document", ...args], [], 2, "INVALID_ARGUMENT");
  }
});

test("search keeps default server scope and explicit multi-source behavior without source discovery", async t => {
  const payload = { query: "sample", sections: [], images: [], events: [], entities: [],
    relations: [], source_hits: [], exploration_id: null, summary: "", stats: {} };
  const { run, requests } = await mockSag(t, () => ({ body: payload }));
  for (const flags of [[], ["--source", "A", "B", "A"]]) {
    assert.deepEqual(result(await run("search", "sample", ...flags, "--json")), payload);
  }
  const body = { query: "sample", save_exploration: false };
  assert.deepEqual(requests, [body, { ...body, source_ids: ["A", "B"] }].map(b =>
    ({ method: "POST", path: base + "/search", body: b })));
});
