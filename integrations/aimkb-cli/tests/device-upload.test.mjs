import assert from "node:assert/strict";
import { readFile, truncate, writeFile } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import { inspectPersonalUpload } from "@zleap-ai/sag-sdk/personal";
import { mockDevice, api, client, expires, identity } from "./support/device.mjs";

const docs = api + "/sources/test_14/documents";
const key = "synthetic-upload-014";
const filename = "模拟 上传 14.md";
const content = Buffer.from("private-upload-content\n中文\r\n");
const sensitive = /private-upload-content|mock-sag-only|synthetic-session|authorization:|bearer /i;
const receipt = {
  id: "doc_14", source_id: "test_14", operation_id: "op_14", job_id: "job_14", filename,
  content_type: "application/octet-stream", size_bytes: content.length, status: "pending",
  chunk_count: 0, event_count: 0, progress: 0, token_usage: 0, error: null,
  created_at: expires, updated_at: expires,
};

async function fixture(t, changeOnDiscovery = false) {
  const uploads = [];
  const mock = await mockDevice(t, async ({ method, path, body, operationKey }) => {
    if (path === docs && method === "POST") {
      const part = body.get("file");
      uploads.push({
        key: operationKey, fields: [...body.keys()], name: part.name,
        type: part.type, bytes: Buffer.from(await part.arrayBuffer()),
      });
      return { status: 201, body: receipt };
    }
    if (path === client + "/operations/" + key) return { body: {
      operation_id: receipt.operation_id, status: "completed", http_status: 201, response: receipt,
    } };
    if (path === api + "/jobs/job_14") return { body: {
      id: receipt.job_id, type: "process_document", status: "succeeded",
      source_id: receipt.source_id, document_id: receipt.id, progress: 1, attempts: 1,
      error: null, created_at: expires, started_at: expires, finished_at: expires,
    } };
    return { status: 404 };
  }, {
    files: [filename],
    onDiscovery: () => changeOnDiscovery && writeFile(file, Buffer.alloc(content.length, 1)),
  });
  const { home, calls } = mock;
  const file = join(home, filename);
  await writeFile(file, content);
  async function run(exit = 0, source = receipt.source_id, ...flags) {
    const result = await mock.run("document", "upload", file, "--source", source,
      "--operation-key", key, "--json", ...flags);
    assert.doesNotMatch(result.stdout + result.stderr, sensitive);
    const parsed = JSON.parse(result.stdout);
    assert.equal(result.code, exit, parsed.error?.message);
    assert.equal(parsed.schema, "aimkb.cli.v1");
    assert.equal(parsed.ok, !exit);
    return exit ? parsed.error : parsed.data;
  }
  return { file, home, run, calls, uploads };
}

test("device SDK accepts exactly 25 MiB; one extra byte fails before any CLI request", async t => {
  const { file, run, calls } = await fixture(t);
  const limit = 25 * 1024 * 1024;
  await truncate(file, limit);
  const snapshot = await inspectPersonalUpload(file);
  assert.equal(snapshot.sizeBytes, limit);
  assert.equal(snapshot.filename, filename);
  await truncate(file, limit + 1);
  await assert.rejects(inspectPersonalUpload(file), { code: "FILE_TOO_LARGE" });
  assert.equal((await run(2)).code, "FILE_TOO_LARGE");
  assert.deepEqual(calls, []);
});

test("device upload sends one multipart file, preserves receipt, and --wait recovers by key", async t => {
  const { home, run, calls, uploads } = await fixture(t);
  assert.deepEqual(await run(), { ...receipt, operationKey: key });
  assert.deepEqual(calls, [...identity, ["POST", docs, true]]);
  const waited = await run(0, " " + receipt.source_id + " ", "--wait", "--timeout", "5000");
  assert.equal(waited.accepted, true);
  assert.equal(waited.status, "pending");
  assert.equal(waited.job.id, receipt.job_id);
  assert.equal(waited.job.status, "succeeded");
  assert.equal(waited.knowledgeAvailable, null);
  assert.deepEqual(calls, [
    ...identity, ["POST", docs, true], ...identity,
    ["GET", client + "/operations/" + key, true], ["GET", api + "/jobs/job_14", true],
  ]);
  assert.deepEqual(uploads, [
    { key, fields: ["file"], name: filename, type: "application/octet-stream", bytes: content },
  ]);
  const raw = await readFile(join(home, "personal-operations.json"), "utf8");
  assert.doesNotMatch(raw, sensitive);
  assert.ok(!raw.includes(filename));
  const { entries } = JSON.parse(raw);
  assert.equal(entries.length, 1);
  assert.equal(entries[0].operation, "document.upload");
  assert.equal(entries[0].completed, true);
});

test("device upload rejects same-size content changes after snapshot without a POST", async t => {
  const { run, calls } = await fixture(t, true);
  assert.equal((await run(2)).code, "FILE_CHANGED");
  assert.deepEqual(calls, identity);
});
