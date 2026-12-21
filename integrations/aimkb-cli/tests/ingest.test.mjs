import assert from "node:assert/strict";
import { rm, writeFile } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import { mockAimLocal, json, preflight, source, detail } from "./support/aim-local.mjs";

const docs = detail + "/documents";
const target = docs + "/ingest";
const key = "synthetic-ingest-015";
const secret = /body-marker-015|title-marker-015|author-marker-015|private-response/i;
const title = "合成报告 title-marker-015 🧪";
const text = "  \r\n# 中文 body-marker-015 🧪  \r\n\r\n- 甲\n\t- 乙\n\n    x = 1  \n\n";
const messages = [
  { text, author: "author-marker-015", ts: "2026-12-15T03:00:00Z", role: "user", thread: "mock" },
  { text: "\n**模拟回复** e\u0301 🧪\r\n", role: "assistant" },
];
const receipt = { id: "doc_15", source_id: source.id, job_id: "job_15", status: "pending" };
const jobPath = "/api/v1/jobs/" + receipt.job_id;
const job = {
  id: receipt.job_id, source_id: source.id, document_id: receipt.id, status: "succeeded",
  type: "process_document", progress: 1, attempts: 1, error: null, created_at: source.created_at,
  started_at: null, finished_at: source.updated_at,
};
const doc = {
  id: receipt.id, source_id: source.id, filename: title + ".md", content_type: "text/markdown",
  size_bytes: 200, status: "ready", progress: 100, has_publication: true,
  chunk_count: 1, event_count: 1, token_usage: 0, error: null, preview: text,
  created_at: source.created_at, updated_at: source.updated_at,
};

async function setup(t, respond, connectionMs) {
  const files = [];
  t.after(async () => { for (const path of files) await rm(path, { force: true }); });
  const mock = await mockAimLocal(t, req => {
    const custom = respond?.(req);
    if (custom) return custom;
    if (req.method === "POST" && req.path === target)
      return { status: 201, body: { ...receipt, text, filename: title, extra: "private-response" } };
    if (req.method === "GET" && req.path === jobPath) return { body: job };
    if (req.method === "GET" && req.path === docs + "/" + receipt.id) return { body: doc };
  }, connectionMs);
  const file = async (name, data) => {
    const path = join(mock.home, name);
    files.push(path);
    await writeFile(path, data);
    return path;
  };
  const run = async (...args) => {
    const result = await mock.run(...args);
    assert.doesNotMatch(result.stdout + result.stderr, secret);
    return result;
  };
  const ingest = (...args) => run("document", "ingest", "--source", source.id, "--json", ...args);
  const submit = (...args) => ingest("--operation-key", key, "--text", text, ...args);
  const checkLog = async () => {
    const raw = await mock.journal();
    assert.doesNotMatch(raw, secret);
    assert.doesNotMatch(raw, /Bearer|mock-sag-only|simulated\.local|输入 文档|模拟 消息/);
    const { entries } = JSON.parse(raw);
    assert.equal(entries.length, 1);
    assert.equal(entries[0].operation, "documents.ingest");
  };
  return { ...mock, run, file, ingest, submit, checkLog };
}

test("compiled aim-local create -> ingest keeps exact Markdown and title, acceptance is not completion", async t => {
  const { run, paths, writes, journal } = await setup(t);
  const created = json(await run("source", "create", source.name, "--json"));
  const start = paths().length;
  const args = ["document", "ingest", "--source", " " + created.id + " ", "--text", text, "--title", title];
  const saved = json(await run(...args, "--json"));
  assert.deepEqual(paths().slice(start), [...preflight, target]);
  assert.deepEqual(writes().slice(1), [{ method: "POST", path: target, body: { title, text } }]);
  assert.equal(saved.operation, "documents.ingest");
  assert.equal(saved.outcome, "confirmed");
  assert.equal(saved.accepted, true);
  assert.equal(saved.sourceId, created.id);
  assert.equal(saved.documentId, receipt.id);
  assert.equal(saved.jobId, receipt.job_id);
  assert.equal(saved.status, receipt.status);
  assert.equal(saved.jobFinished, null);
  assert.equal(saved.knowledgeAvailable, null);
  assert.ok(saved.checks.some(row => row.includes("job get job_15")));
  assert.deepEqual(json(await run("operation", "get", saved.operationKey, "--json")), saved);
  const human = await run(...args);
  assert.equal(human.code, 0);
  assert.match(human.stdout, /accepted.*mock_source_013.*doc_15.*pending.*job_15.*not checked.*unverified/is);
  assert.doesNotMatch(await journal(), secret);
  assert.equal(writes().length, 2);
});

test("UTF-8 file with BOM, no title, same inline text shares a key; changed input conflicts", async t => {
  const { file, ingest, submit, writes, checkLog, run } = await setup(t);
  const path = await file("输入 文档.md", "\uFEFF" + text);
  const args = ["--operation-key", key, "--text-file", path];
  const result = json(await ingest(...args));
  assert.deepEqual(writes(), [{ method: "POST", path: target, body: { text } }]);
  assert.deepEqual(json(await submit()), result);
  assert.deepEqual(json(await submit("--title", "   ")), result);
  await writeFile(path, text + "改变");
  json(await ingest(...args), 50, "CONFIG_CONFLICT");
  json(await submit("--title", title), 50, "CONFIG_CONFLICT");
  json(await run("document", "ingest", "--source", "other", "--text", text,
    "--operation-key", key, "--json"), 50, "CONFIG_CONFLICT");
  assert.equal(writes().length, 1);
  await checkLog();
});

test("messages go to the supported endpoint in order without text or a formatted preview", async t => {
  const { file, ingest, writes, checkLog } = await setup(t);
  const input = [messages[0], { ...messages[1], author: null, thread: null, ts: null }];
  const path = await file("模拟 消息.json", "\uFEFF" + JSON.stringify(input));
  const args = ["--messages-file", path, "--title", title, "--operation-key", key];
  const saved = json(await ingest(...args, "--wait"));
  assert.equal(saved.job.status, "succeeded");
  assert.equal(json(await ingest(...args)).documentId, receipt.id);
  await writeFile(path, JSON.stringify([...messages].reverse()));
  json(await ingest(...args), 50, "CONFIG_CONFLICT");
  assert.deepEqual(writes(), [{ method: "POST", path: target, body: { messages, title } }]);
  await checkLog();
});

test("missing, repeated, ambiguous and blank inputs fail without a network request", async t => {
  const { run, requests, journal } = await setup(t);
  const sourceArgs = ["--source", source.id];
  const body = ["--text", text];
  for (const args of [
    body, [...body, "--source", "   "], [...body, "--source", "../bad"],
    [...sourceArgs, ...body, "--source", "other"], sourceArgs,
    [...sourceArgs, "--text", ""], [...sourceArgs, "--text", "\t\n　 "],
    [...sourceArgs, ...body, "--text", "abc"], [...sourceArgs, ...body, "--text-file", ""],
    [...sourceArgs, "--messages-file", "missing", "--text-file", "missing"],
    [...sourceArgs, ...body, "--messages-file", "missing"],
    [...sourceArgs, "--text-file", ""], [...sourceArgs, "--messages-file", " "],
    [...sourceArgs, "--text", "--wait"], [...sourceArgs, ...body, "--timeout", "0"],
    [...sourceArgs, ...body, "extra"],
  ]) json(await run("document", "ingest", ...args, "--json"), 2, "INVALID_ARGUMENT");
  assert.deepEqual(requests, []);
  await assert.rejects(journal(), { code: "ENOENT" });
});

test("invalid UTF-8, blank or missing files and malformed messages never claim a key or echo input", async t => {
  const { file, ingest, home, requests, journal } = await setup(t);
  json(await ingest("--text-file", join(home, "missing.md")), 2, "FILE_NOT_FOUND");
  json(await ingest("--text-file", home), 2, "INVALID_ARGUMENT");
  const path = await file("输入 文档.md", "");
  for (const data of ["", "\uFEFF\n　\t", Buffer.from([0x61, 0xc0, 0x80])]) {
    await writeFile(path, data);
    json(await ingest("--text-file", path), 2, "INVALID_ARGUMENT");
  }
  for (const data of ["body-marker-015{", "null", "[]", "{}", '[{"text":"\\ud800"}]',
    JSON.stringify([{ text }, { text: "  " }]), JSON.stringify([{ text, author: 123 }]),
    JSON.stringify([{ role: "body-marker-015" }])]) {
    await writeFile(path, data);
    json(await ingest("--messages-file", path), 2, "INVALID_ARGUMENT");
  }
  assert.deepEqual(requests, []);
  await assert.rejects(journal(), { code: "ENOENT" });
});

test("a replay with --wait only polls the actual job and never implies publication", async t => {
  let count = 0;
  const { submit, paths, writes, checkLog } = await setup(t, req => {
    if (req.path === jobPath && !count++) return { body: { ...job, status: "running", progress: 0.5 } };
  });
  const accepted = json(await submit());
  assert.equal(accepted.job, undefined);
  const completed = json(await submit("--wait", "--timeout", "6000"));
  assert.equal(completed.operationKey, accepted.operationKey);
  assert.equal(completed.job.status, "succeeded");
  assert.equal(completed.job.id, accepted.jobId);
  assert.equal(completed.jobFinished, true);
  assert.equal(completed.knowledgeAvailable, null);
  assert.deepEqual(paths(), [...preflight, target, ...preflight, jobPath, jobPath]);
  assert.equal(writes().length, 1);
  await checkLog();
});

test("no job ID returns document checks and waits only on the accepted document", async t => {
  const { submit, paths, writes, run } = await setup(t, req => {
    if (req.path === target) return { status: 201, body: { ...receipt, job_id: null } };
  });
  const accepted = json(await submit());
  assert.equal(accepted.jobId, undefined);
  assert.equal(accepted.jobFinished, null);
  assert.ok(accepted.checks.some(row => row.includes("document status doc_15 --source mock_source_013")));
  assert.ok(!accepted.checks.some(row => row.includes("job get")));
  const done = json(await submit("--wait"));
  assert.equal(done.document.status, "ready");
  assert.equal(done.knowledgeAvailable, true);
  assert.equal(done.jobId, undefined);
  assert.equal(done.jobFinished, null);
  assert.deepEqual(paths(), [...preflight, target, ...preflight, docs + "/" + receipt.id]);
  const human = await run("document", "ingest", "--source", source.id, "--text", text, "--wait");
  assert.equal(human.code, 0);
  assert.match(human.stdout, /Document status.*ready.*No job ID returned.*published/is);
  assert.equal(writes().length, 1);
});

for (const [status, exit, code] of [[403, 21, "PERMISSION_DENIED"], [422, 2, "INVALID_ARGUMENT"]]) {
  test("ingest " + status + " is a durable rejection without a content echo or resubmit", async t => {
    const { submit, writes, checkLog } = await setup(t, req => {
      if (req.path === target) return { status, body: { error: { message: text, code: "private-response" } } };
    });
    for (let i = 0; i < 2; i++) {
      const error = json(await submit("--wait"), exit, code);
      assert.equal(error.details.outcome, "failed");
      assert.equal(error.details.sourceId, source.id);
      assert.equal(error.details.operationKey, key);
      assert.equal(error.details.accepted, undefined);
    }
    assert.equal(writes().length, 1);
    await checkLog();
  });
}

for (const [name, response, exit, code] of [
  ["lost response", { stream: res => res.destroy() }, 10, "NETWORK_UNREACHABLE"],
  ["wrong source", { status: 201, body: { ...receipt, source_id: "different" } }, 70, "INVALID_RESPONSE"],
  ["missing document", { status: 201, body: { source_id: source.id, job_id: "other" } }, 70, "INVALID_RESPONSE"],
]) {
  test("ingest " + name + " keeps an unknown outcome and blocks duplicate submissions", async t => {
    const { submit, ingest, run, writes, checkLog } = await setup(t, req => {
      if (req.path === target) return response;
    }, 1200);
    const error = json(await submit("--wait"), exit, code);
    assert.equal(error.details.operationKey, key);
    assert.equal(error.details.outcome, "unknown");
    assert.match(error.hint, /document list --source mock_source_013/);
    assert.equal(json(await run("operation", "get", key, "--json")).outcome, "unknown");
    json(await submit(), 11, "SERVICE_NOT_READY");
    json(await ingest("--text", text, "--operation-key", key + "-other"), 11, "SERVICE_NOT_READY");
    assert.equal(writes().length, 1);
    await checkLog();
  });
}

for (const [name, response, exit, code] of [
  ["forbidden", { status: 403, body: { error: { code: "private-response", message: text } } }, 21, "PERMISSION_DENIED"],
  ["unavailable", { status: 503, body: { error: { message: text } } }, 11, "SERVICE_NOT_READY"],
  ["processing failure", { body: { ...job, status: "failed", error: text } }, 31, "PROCESSING_FAILED"],
]) {
  test("ingest tracking " + name + " keeps acceptance and withholds worker diagnostics", async t => {
    const { submit, writes, checkLog } = await setup(t, req => {
      if (req.path === jobPath) return response;
    });
    const error = json(await submit("--wait"), exit, code);
    assert.equal(error.details.accepted, true);
    if (exit !== 31) assert.match(error.message, /accepted/i);
    assert.equal(error.details.documentId, receipt.id);
    assert.equal(error.details.jobId, receipt.job_id);
    assert.equal(error.details.jobFinished, exit === 31 ? true : null);
    assert.match(error.hint, /document status doc_15 --source mock_source_013/);
    assert.equal(json(await submit()).outcome, "confirmed");
    assert.equal(writes().length, 1);
    await checkLog();
  });
}
