import assert from "node:assert/strict";
import test from "node:test";
import { mockSag } from "./support/mock-sag.mjs";

const query = "sample";
const empty = {
  query, sections: [], events: [], entities: [], relations: [], source_hits: [],
  summary: "", exploration_id: null, stats: {},
};
const hit = {
  ...empty,
  sections: [{ source_id: "A", chunk_id: "one", heading: "Heading", content: "Excerpt", rank: 1, score: 1 }],
};
const searchRequest = (options = {}) => ({
  method: "POST", path: "/api/v1/search", body: { query, save_exploration: false, ...options },
});

test("omitting --source uses the backend default without source_ids", async (t) => {
  const { requests, run } = await mockSag(t, () => ({ body: hit }));
  const result = await run("search", query, "--json");
  assert.deepEqual(requests, [searchRequest()]);
  assert.equal(result.code, 0);
  const evidence_ref = "eyJ2IjoxLCJzb3VyY2VJZCI6IkEiLCJjaHVua0lkIjoib25lIn0";
  assert.deepEqual(JSON.parse(result.stdout), {
    schema: "aimkb.cli.v1", ok: true, data: { ...hit, sections: [{ ...hit.sections[0], evidence_ref }] },
  });
});

test("trim, drop blanks and deduplicate IDs in input order", async (t) => {
  const { requests, run } = await mockSag(t, () => ({ body: hit }));
  const result = await run("search", query, "--source", " A ", "B", "A", "  ",
    "--top-k", "2", "--strategy", "multi", "--json");
  assert.deepEqual(requests, [searchRequest({ source_ids: ["A", "B"], top_k: 2, strategy: "multi" })]);
  assert.equal(result.code, 0);
  assert.equal(JSON.parse(result.stdout).ok, true);
});

test("repeated --source keeps case, punctuation, internal spaces and first occurrence", async (t) => {
  const { requests, run } = await mockSag(t, () => ({ body: hit }));
  const result = await run("search", query, "--source", "  ", "B", "A", "--source", " B ", "a", " x-y_1 2 ",
    "--strategy", "vector");
  assert.deepEqual(requests, [searchRequest({ source_ids: ["B", "A", "a", "x-y_1 2"], strategy: "vector" })]);
  assert.equal(result.code, 0);
  assert.match(result.stdout, /Excerpt/);
});

for (const [name, args] of [
  ["empty value", ["--source", ""]],
  ["inline empty value", ["--source="]],
  ["only whitespace", ["--source", " ", "\t", "\u3000"]],
  ["missing value", ["--source"]],
]) {
  test(name + " returns INVALID_ARGUMENT without any request", async (t) => {
    const { requests, run } = await mockSag(t, () => ({ body: hit }));
    const result = await run("--json", "search", query, ...args);
    assert.deepEqual(requests, []);
    assert.equal(result.code, 2);
    const failure = JSON.parse(result.stdout);
    assert.equal(failure.schema, "aimkb.cli.v1");
    assert.equal(failure.ok, false);
    assert.equal(failure.error.code, "INVALID_ARGUMENT");
    assert.match(failure.error.message, /--source/);
  });
}

test("blank scope reports a human-readable error on stderr", async (t) => {
  const { requests, run } = await mockSag(t, () => ({ body: hit }));
  const result = await run("search", query, "--source", "   ");
  assert.deepEqual(requests, []);
  assert.equal(result.code, 2);
  assert.equal(result.stdout, "");
  assert.match(result.stderr, /INVALID_ARGUMENT.*--source/);
});

for (const [name, id, status] of [
  ["unknown source with no matches", "unknown", 200],
  ["unknown source rejected by server", "unknown", 404],
  ["access denied", "restricted", 403],
  ["service unavailable", "A", 503],
]) {
  test(name + " never retries without a scope", async (t) => {
    const { requests, run } = await mockSag(t, () => ({
      status, body: status === 200 ? empty : { error: { message: "Test failure" } },
    }));
    const result = await run("search", query, "--source", id, "--json");
    assert.deepEqual(requests, [searchRequest({ source_ids: [id] })]);
    const output = JSON.parse(result.stdout);
    assert.equal(output.ok, status === 200);
    if (status === 200) {
      assert.equal(result.code, 0);
      assert.deepEqual(output.data.sections, []);
    } else {
      assert.notEqual(result.code, 0);
      assert.equal(output.error.status, status);
    }
  });
}
