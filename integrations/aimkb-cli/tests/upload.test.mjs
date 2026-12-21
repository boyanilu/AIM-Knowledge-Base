import assert from "node:assert/strict";
import { mkdirSync, rmdirSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { rm, truncate, writeFile } from "node:fs/promises";
import test from "node:test";
import { mockAimLocal, json, preflight, source, routes, detail } from "./support/aim-local.mjs";

const MiB = 1024 * 1024;
const caps = "/api/v1/system/capabilities";
const docs = detail + "/documents";
const key = "upload-test-014";
const content = Buffer.from("synthetic-file-014\n合成内容\r\n\0");
const receipt = { id: "doc_14", source_id: source.id, job_id: "job_14", status: "pending" };
const jobPath = "/api/v1/jobs/job_14";
const job = {
  id: receipt.job_id, source_id: source.id, document_id: receipt.id, status: "succeeded",
  type: "process_document", progress: 1, attempts: 1, error: null, created_at: source.created_at,
  started_at: null, finished_at: source.updated_at,
};
const limits = { max_upload_mb: 2, allowed_upload_exts: [".md", ".txt", ".pdf"] };

async function setup(t, { name = "sample.txt", respond, uploadMs = 5000 } = {}) {
  let file;
  t.after(async () => { if (file) await rm(file, { force: true }); });
  const mock = await mockAimLocal(t, req => {
    const custom = respond?.(req, file);
    if (custom) return custom;
    if (req.path === caps) return { body: limits };
    if (req.method === "POST" && req.path === docs)
      return { status: 201, body: { ...receipt, extra: "private-response" } };
    if (req.path === jobPath && req.method === "GET") return { body: job };
  }, 5000, uploadMs);
  file = join(mock.home, name);
  await writeFile(file, content);
  const upload = (...args) => mock.run("document", "upload", file, "--source", source.id,
    "--operation-key", key, "--json", ...args);
  return { ...mock, file, upload, posts: () => mock.writes().filter(req => req.path === docs) };
}

test("compiled local create -> upload sends a single byte-exact multipart and only reports acceptance", async t => {
  const name = "合成 验收 文档.MD";
  const { file, run, posts, journal, paths } = await setup(t, { name });
  const created = json(await run("source", "create", source.name, "--json"));
  assert.equal(created.id, source.id);
  const start = paths().length;
  const result = json(await run("document", "upload", file, "--source", created.id, "--json"));
  assert.deepEqual(paths().slice(start), [...preflight, caps, docs]);
  assert.equal(result.sourceId, source.id);
  assert.equal(result.documentId, receipt.id);
  assert.equal(result.jobId, receipt.job_id);
  assert.equal(result.status, "pending");
  assert.equal(result.accepted, true);
  assert.equal(result.jobFinished, null);
  assert.equal(result.knowledgeAvailable, null);
  assert.equal(result.outcome, "confirmed");
  assert.equal(posts().length, 1);
  const form = posts()[0].body;
  assert.deepEqual([...form.keys()], ["file"]);
  const part = form.get("file");
  assert.equal(part.name, name);
  assert.equal(part.type, "text/markdown");
  assert.deepEqual(Buffer.from(await part.arrayBuffer()), content);
  const human = await run("document", "upload", name, "--source", created.id);
  assert.equal(human.code, 0);
  assert.match(human.stdout, /accepted.*mock_source_013.*doc_14.*pending.*job_14.*not checked.*unverified/is);
  assert.doesNotMatch(human.stdout, /finished|succeeded|synthetic-file-014/i);
  assert.equal(posts().length, 1);
  assert.doesNotMatch(await journal(), /合成|synthetic-file|simulated\.local|private-response|\.MD/i);
});

test("same-key --wait checks only the actual job and a changed file cannot reuse its key", async t => {
  const { file, run, upload, posts, paths } = await setup(t);
  const first = json(await upload());
  const result = json(await upload("--wait", "--timeout", "3000"));
  assert.equal(result.operationKey, key);
  assert.equal(result.job.status, "succeeded");
  assert.equal(result.job.id, first.jobId);
  assert.equal(result.jobFinished, true);
  assert.equal(result.knowledgeAvailable, null);
  assert.equal(paths().filter(p => p === jobPath).length, 1);
  assert.equal(json(await run("operation", "get", key, "--json")).documentId, receipt.id);
  await writeFile(file, Buffer.alloc(content.length, 1));
  json(await upload(), 50, "CONFIG_CONFLICT");
  assert.equal(posts().length, 1);
});

test("no job ID only follows the received document ID under --wait", async t => {
  const { upload, paths } = await setup(t, { respond({ path }) {
    if (path === docs) return { status: 201, body: { ...receipt, job_id: null } };
    if (path === docs + "/doc_14") return { body: {
      ...receipt, status: "ready", filename: "sample.txt", content_type: "text/plain", has_publication: true,
      size_bytes: content.length, chunk_count: 1, event_count: 1, progress: 100, token_usage: 0,
      error: null, created_at: source.created_at, updated_at: source.updated_at,
    } };
  } });
  const data = json(await upload("--wait"));
  assert.equal(data.jobId, undefined);
  assert.equal(data.jobFinished, null);
  assert.equal(data.document.status, "ready");
  assert.equal(data.knowledgeAvailable, true);
  assert.deepEqual(paths(), [...preflight, caps, docs, docs + "/doc_14"]);
});

test("no directory, empty file, missing file or implicit source, and no network on invalid inputs", async t => {
  const { file, home, run, requests } = await setup(t);
  const args = ["--source", source.id, "--json"];
  for (const [params, code] of [
    [[home, ...args], "INVALID_ARGUMENT"], [[join(home, "absent.txt"), ...args], "FILE_NOT_FOUND"],
    [[file, "--json"], "INVALID_ARGUMENT"], [[file, "--source", "  ", "--json"], "INVALID_ARGUMENT"],
    [[file, "--source", "../other", "--json"], "INVALID_ARGUMENT"], [[file, file, ...args], "INVALID_ARGUMENT"],
    [[file, "--source", "another", ...args], "INVALID_ARGUMENT"],
    [[file, "--source", "--wait", "--json"], "INVALID_ARGUMENT"],
  ]) json(await run("document", "upload", ...params), 2, code);
  await truncate(file, 0);
  json(await run("document", "upload", file, ...args), 2, "INVALID_ARGUMENT");
  assert.deepEqual(requests, []);
});

test("dynamic extension rules use the last suffix; empty allowlist means unrestricted", async t => {
  let unrestricted = false;
  const { upload, posts } = await setup(t, { name: "synthetic.pdf.unknown", respond({ path }) {
    if (path === caps && unrestricted) return { body: { ...limits, allowed_upload_exts: [] } };
  } });
  json(await upload(), 2, "UNSUPPORTED_FILE_TYPE");
  assert.equal(posts().length, 0);
  unrestricted = true;
  assert.equal(json(await upload()).documentId, receipt.id);
  assert.equal(posts()[0].body.get("file").type, "application/octet-stream");
});

test("server limit inclusive at 1 MiB, one byte above rejected, higher limit permits >25 MiB", async t => {
  let max = 1;
  const { file, upload, posts, run } = await setup(t, { name: "bounded.pdf", uploadMs: 12000, respond({ path }) {
    if (path === caps) return { body: { ...limits, max_upload_mb: max } };
  } });
  await truncate(file, MiB + 1);
  const error = json(await upload(), 2, "FILE_TOO_LARGE");
  assert.equal(error.details.maxBytes, MiB);
  assert.equal(posts().length, 0);
  await truncate(file, MiB);
  json(await upload());
  assert.equal(posts()[0].body.get("file").size, MiB);
  max = 26;
  await truncate(file, 26 * MiB);
  json(await run("document", "upload", file, "--source", source.id, "--json"));
  assert.equal(posts()[1].body.get("file").size, 26 * MiB);
  assert.equal(posts()[1].body.get("file").type, "application/pdf");
});

test("the plugin default is not a hard limit for direct local uploads", async t => {
  const { file, upload, posts } = await setup(t, { uploadMs: 30_000, respond({ path }) {
    if (path === caps) return { body: { ...limits, max_upload_mb: 128 } };
  } });
  await truncate(file, 100 * MiB + 1);
  assert.equal(json(await upload()).accepted, true);
  assert.equal(posts()[0].body.get("file").size, 100 * MiB + 1);
});

test("missing or malformed upload rules fail closed, and no fallback to DSH", async t => {
  const cases = [
    {}, { max_upload_mb: 1 }, { ...limits, allowed_upload_exts: [""] },
    { ...limits, max_upload_mb: 0 }, { ...limits, max_upload_mb: "2" },
  ];
  const { upload, paths, journal } = await setup(t, { respond({ path }) {
    if (path === caps) return { body: cases.shift() };
  } });
  const count = cases.length;
  for (let i = 0; i < count; i++) json(await upload(), 70, "INVALID_RESPONSE");
  assert.deepEqual(paths(), Array(count).fill([...preflight, caps]).flat());
  await assert.rejects(journal(), { code: "ENOENT" });
});

test("replacement during preflight is detected before a POST or a journal claim", async t => {
  const { upload, posts, journal } = await setup(t, { respond({ path }, file) {
    if (path === caps) writeFileSync(file, Buffer.alloc(content.length, 2));
  } });
  json(await upload(), 2, "FILE_CHANGED");
  assert.equal(posts().length, 0);
  await assert.rejects(journal(), { code: "ENOENT" });
});

test("a change while waiting for the journal lock is rejected before submission", async t => {
  const { upload, posts, journal } = await setup(t, { respond({ path }, file) {
    if (path !== caps) return;
    const lock = join(dirname(file), "local-operations.json.lock");
    mkdirSync(lock);
    setTimeout(() => {
      try { writeFileSync(file, Buffer.alloc(content.length, 3)); }
      finally { rmdirSync(lock); }
    }, 150);
  } });
  json(await upload(), 2, "FILE_CHANGED");
  assert.equal(posts().length, 0);
  await assert.rejects(journal(), { code: "ENOENT" });
});

for (const [status, exit, code] of [
  [413, 2, "FILE_TOO_LARGE"], [415, 2, "UNSUPPORTED_FILE_TYPE"],
]) {
  test("upload rejection " + status + " is retained without a second POST", async t => {
    const { upload, posts } = await setup(t, { respond({ path }) {
      if (path === docs) return { status, body: { error: { message: "private-response" } } };
    } });
    for (let n = 0; n < 2; n++) {
      const error = json(await upload(), exit, code);
      assert.equal(error.details.operationKey, key);
      assert.equal(error.details.outcome, "failed");
      assert.equal(error.details.sourceId, source.id);
    }
    assert.equal(posts().length, 1);
  });
}

for (const [name, response, exit, code] of [
  ["upload timeout", { status: 201, stall: true }, 10, "REQUEST_TIMEOUT"],
  ["wrong source", { status: 201, body: { ...receipt, source_id: "another" } }, 70, "INVALID_RESPONSE"],
]) {
  test(name + " leaves the operation unknown, without automatic retries", async t => {
    const { upload, posts, run } = await setup(t, { uploadMs: 800, respond({ path }) {
      if (path === docs) return response;
    } });
    const error = json(await upload("--wait", "--timeout", "6000"), exit, code);
    assert.equal(error.details.outcome, "unknown");
    assert.match(error.hint, /document list --source mock_source_013/);
    assert.equal(json(await run("operation", "get", key, "--json")).outcome, "unknown");
    json(await upload(), 11, "SERVICE_NOT_READY");
    assert.equal(posts().length, 1);
  });
}

test("job access denied after upload keeps accepted document and never re-sends it", async t => {
  const { upload, posts } = await setup(t, { respond({ path }) {
    if (path === jobPath) return { status: 403 };
  } });
  const error = json(await upload("--wait"), 21, "PERMISSION_DENIED");
  assert.equal(error.details.accepted, true);
  assert.equal(error.details.documentId, receipt.id);
  assert.equal(error.details.jobId, receipt.job_id);
  assert.equal(error.details.jobFinished, null);
  assert.equal(json(await upload()).outcome, "confirmed");
  assert.equal(posts().length, 1);
});
