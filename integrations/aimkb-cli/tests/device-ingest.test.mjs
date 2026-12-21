import assert from "node:assert/strict";
import { readFile, writeFile } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import { mockDevice, api, expires, identity } from "./support/device.mjs";

const source = "test_15";
const target = api + "/sources/" + source + "/documents/ingest";
const key = "synthetic-ingest-015";
const sensitive = /private-|模拟 输入|mock-sag-only|synthetic-session|authorization:|bearer /i;

for (const [flag, filename, input, denied] of [
  ["--text-file", "模拟 输入.md", {
    title: "private-title 中文",
    text: "\uFEFF\r\n# private-heading 🧪  \r\n\r\n    private-code\n\n- 多行 **private-body**  \n",
  }],
  ["--messages-file", "模拟 输入.json", { messages: [
    { text: "private-first 一\n第二行", author: "private-author", role: "user",
      ts: "2026-12-15T01:00:00Z", thread: "private-thread" },
    { text: "private-second 二 🧪", role: "assistant" },
  ] }],
  ["--text-file", "拒绝.md", { text: "private-denied" }, true],
]) {
  test("device ingest " + flag + (denied ? " withholds a server echo on rejection"
    : " preserves the SDK payload, operation key and original receipt"), async t => {
    const content = input.text ?? JSON.stringify(input.messages);
    const receipt = {
      id: "doc_15", source_id: source, operation_id: "op_15", job_id: "job_15",
      filename: "text.txt", content_type: "text/plain", size_bytes: Buffer.byteLength(content),
      status: "pending", chunk_count: 0, event_count: 0, progress: 0, token_usage: 0, error: null,
      created_at: expires, updated_at: expires,
    };
    const mock = await mockDevice(t, ({ method, path }) => {
      if (method === "POST" && path === target) return denied
        ? { status: 403, body: { error: { message: content, code: content } } }
        : { status: 201, body: receipt };
      return { status: 404 };
    }, { files: [filename] });
    const { home, calls } = mock;
    const file = join(home, filename);
    await writeFile(file, content, "utf8");
    const result = await mock.run("document", "ingest", "--source", source, flag, file,
      ...(input.title ? ["--title", input.title] : []), "--operation-key", key, "--json");
    assert.doesNotMatch(result.stdout + result.stderr, sensitive);
    const output = JSON.parse(result.stdout);
    assert.equal(result.code, denied ? 21 : 0, output.error?.message);
    assert.equal(output.schema, "aimkb.cli.v1");
    assert.equal(output.ok, !denied);
    if (denied) {
      assert.equal(output.error.code, "PERMISSION_DENIED");
      assert.equal(output.error.details.operationKey, key);
      assert.equal(output.error.details.outcome, "failed");
    } else assert.deepEqual(output.data, { ...receipt, operationKey: key });
    assert.deepEqual(calls, [
      ...identity, ["POST", target, true],
    ]);
    const submitted = mock.requests.find(request => request.method === "POST" && request.path === target);
    assert.deepEqual(submitted.body, input);
    assert.equal(submitted.operationKey, key);

    const journal = await readFile(join(home, "personal-operations.json"), "utf8");
    assert.doesNotMatch(journal, sensitive);
    const { entries } = JSON.parse(journal);
    assert.equal(entries.length, 1);
    assert.equal(entries[0].operation, "document.ingest");
    assert.equal(entries[0].key, key);
    assert.equal(entries[0].completed, !denied);
  });
}
