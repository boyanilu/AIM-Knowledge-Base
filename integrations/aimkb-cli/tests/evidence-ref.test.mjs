import assert from "node:assert/strict";
import { existsSync } from "node:fs";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";
import { mockSag } from "./support/mock-sag.mjs";

// Load the two independent source modules in memory. No installed package or
// plugin files are rebuilt. The fixed vectors also run outside this workspace.
async function loadTs(url) {
  const { outputFiles } = await build({
    entryPoints: [fileURLToPath(url)], bundle: true, write: false,
    platform: "node", format: "esm", target: "node20.19",
  });
  return import("data:text/javascript;base64," + Buffer.from(outputFiles[0].contents).toString("base64"));
}
const codec = await loadTs(new URL("../src/products/sag-personal/knowledge/evidence-ref.ts", import.meta.url));
const { encodeLocalEvidenceRef: encode, decodeLocalEvidenceRef: decode } = codec;
const pluginUrl = new URL("../../dsh-kg/packages/dsh-kg/src/local/api-client.ts", import.meta.url);
const reference = { v: 1, sourceId: "source-1", chunkId: "chunk-1" };
const golden = "eyJ2IjoxLCJzb3VyY2VJZCI6InNvdXJjZS0xIiwiY2h1bmtJZCI6ImNodW5rLTEifQ";
const unicode = { v: 1, sourceId: "资料库-甲", chunkId: "分块_🔍" };
const unicodeGolden = "eyJ2IjoxLCJzb3VyY2VJZCI6Iui1hOaWmeW6ky3nlLIiLCJjaHVua0lkIjoi5YiG5Z2XX_CflI0ifQ";
const raw = (text) => Buffer.from(text, "utf8").toString("base64url");
const jsonRef = (value) => raw(JSON.stringify(value));
const invalid = { code: "INVALID_ARGUMENT", exitCode: 2 };

test("fixed plugin v1 bytes, UTF-8 and key order", () => {
  for (const [ref, expected] of [[reference, golden], [unicode, unicodeGolden]]) {
    assert.equal(encode({ chunkId: ref.chunkId, sourceId: ref.sourceId, v: 1 }), expected);
    assert.deepEqual(decode(expected), ref);
    assert.match(expected, /^[\w-]+$/);
  }
});

test("dsh-kg local and CLI codecs accept each other's exact bytes", async () => {
  assert.ok(existsSync(pluginUrl), "Run the compatibility test with the sibling integrations/dsh-kg checkout");
  const plugin = await loadTs(pluginUrl);
  for (const ref of [reference, unicode, { v: 1, sourceId: " A B ", chunkId: 'x/1+"雪"' }]) {
    const cliBytes = encode(ref);
    const pluginBytes = plugin.encodeLocalEvidenceRef(ref);
    assert.equal(cliBytes, pluginBytes);
    assert.deepEqual(decode(pluginBytes), ref);
    assert.deepEqual(plugin.decodeLocalEvidenceRef(cliBytes), ref);
  }
});

test("the 4096-character limit is inclusive and measured after encoding", () => {
  const value = { v: 1, sourceId: "s", chunkId: "" };
  value.chunkId = "x".repeat(3072 - Buffer.byteLength(JSON.stringify(value)));
  const max = encode(value);
  assert.equal(max.length, 4096);
  assert.deepEqual(decode(max), value);
  const tooLong = { ...value, chunkId: value.chunkId + "x" };
  assert.throws(() => encode(tooLong), invalid);
  assert.throws(() => decode(jsonRef(tooLong)), invalid);
  assert.throws(() => encode({ ...value, chunkId: "库".repeat(1024) }), invalid);
});

test("invalid fields, versions and extra fields are rejected on both paths", () => {
  for (const ref of [
    null, [], "text", {}, { ...reference, v: 2 }, { ...reference, v: "1" },
    { sourceId: "s", chunkId: "c" }, { v: 1, sourceId: "s" }, { v: 1, chunkId: "c" },
    { ...reference, sourceId: "" }, { ...reference, chunkId: " \t" },
    { ...reference, sourceId: 1 }, { ...reference, chunkId: null },
    { ...reference, url: "https://example.invalid" }, { ...reference, extra: true },
  ]) {
    assert.throws(() => encode(ref), invalid);
    assert.throws(() => decode(jsonRef(ref)), invalid);
  }
});

test("decoder rejects malformed UTF-8, noncanonical JSON, padding and alternate trailing bits", () => {
  const malformed = Buffer.concat([
    Buffer.from('{"v":1,"sourceId":"s","chunkId":"'), Buffer.from([0xff]), Buffer.from('"}'),
  ]).toString("base64url");
  const alias = golden.slice(0, -1) + "R";
  assert.deepEqual(Buffer.from(alias, "base64url"), Buffer.from(golden, "base64url"));
  for (const value of [
    undefined, null, 42, "", "ABC!", "a".repeat(4097), golden + "==", "\n" + golden, alias,
    unicodeGolden.replace("_", "/"), raw("not json"), malformed,
    raw('{"v":1,"sourceId":"s","sourceId":"s","chunkId":"c"}'),
    raw('{"v":1, "sourceId":"s","chunkId":"c"}'),
    raw('{"v":1,"sourceId":"s","chunkId":"\\u0063"}'),
    jsonRef({ v: 1, chunkId: "chunk-1", sourceId: "source-1" }),
  ]) assert.throws(() => decode(value), invalid);
});

const section = {
  source_id: "A", chunk_id: "C1", rank: 3, score: 0.75,
  heading: "Sample", content: "Private excerpt", metadata: { page: 2, path: "D:\\mock\\sample.md" },
};
const response = {
  query: "sample", summary: "Summary", sections: [section], images: [{ id: "image-1" }],
  events: [], entities: [], relations: [], source_hits: [], exploration_id: null,
  stats: { has_more: true, requested_strategy: "multi", effective_strategy: "vector", fallback_used: true },
  extension: { retained: true },
};
const refA = "eyJ2IjoxLCJzb3VyY2VJZCI6IkEiLCJjaHVua0lkIjoiQzEifQ";
const refB = "eyJ2IjoxLCJzb3VyY2VJZCI6IkIiLCJjaHVua0lkIjoiQzEifQ";
const second = { ...section, source_id: "B", content: "Second excerpt", rank: 1 };
const noRef = { ...section, source_id: null, rank: 2, content: "Unlinked excerpt" };

test("compiled CLI preserves order, fields and scope, and separates identical chunk IDs across libraries", async (t) => {
  const payload = { ...response, sections: [section, noRef, second] };
  const { run, requests } = await mockSag(t, () => ({ body: payload }));
  const result = await run("search", "sample", "--source", " A ", "B", "A", " ", "--json");
  assert.equal(result.code, 0);
  const output = JSON.parse(result.stdout);
  assert.deepEqual(output, { schema: "aimkb.cli.v1", ok: true, data: {
    ...payload, sections: [{ ...section, evidence_ref: refA }, noRef, { ...second, evidence_ref: refB }],
  } });
  assert.notEqual(refA, refB);
  for (const row of [output.data.sections[0], output.data.sections[2]]) {
    assert.deepEqual(JSON.parse(Buffer.from(row.evidence_ref, "base64url").toString("utf8")),
      { v: 1, sourceId: row.source_id, chunkId: row.chunk_id });
  }
  assert.deepEqual(requests, [{ method: "POST", path: "/api/v1/search",
    body: { query: "sample", source_ids: ["A", "B"], save_exploration: false } }]);
});

test("unlocatable sections stay unchanged, including omitted fields, even next to a valid hit", async (t) => {
  const { source_id, chunk_id, ...neither } = section;
  const rows = [
    neither, { ...neither, source_id }, { ...neither, chunk_id }, noRef,
    { ...section, chunk_id: null }, { ...section, source_id: "" },
    { ...section, chunk_id: "\t " }, { ...section, source_id: "库".repeat(1100) },
  ];
  const valid = { ...section, source_id: unicode.sourceId, chunk_id: unicode.chunkId };
  const { run, requests } = await mockSag(t, () => ({ body: { ...response, sections: [...rows, valid] } }),
    { basePath: "/client/v1/api" });
  const result = await run("search", "sample", "--source", "A", "--strategy", "multi_jev", "--json");
  assert.equal(result.code, 0);
  assert.deepEqual(JSON.parse(result.stdout).data.sections, [...rows, { ...valid, evidence_ref: unicodeGolden }]);
  assert.deepEqual(requests.map((r) => r.path), ["/client/v1/api/search"]);
});

test("human output labels only the matching excerpts and keeps the search notices", async (t) => {
  const { run, requests } = await mockSag(t, () => ({ body: { ...response, sections: [section, noRef, second] } }));
  const result = await run("search", "sample");
  assert.equal(result.code, 0);
  assert.match(result.stdout, /Fallback: yes.*More matches: yes/);
  assert.ok(result.stdout.includes("Private excerpt\nevidence_ref: " + refA));
  assert.ok(result.stdout.includes("Second excerpt\nevidence_ref: " + refB));
  assert.match(result.stdout, /Unlinked excerpt\n\n\[B\]/);
  assert.equal(result.stdout.split("evidence_ref: ").length - 1, 2);
  assert.equal(requests.length, 1);
});

test("upstream references cannot substitute another source or invent missing IDs", async (t) => {
  const sections = [{ ...section, evidence_ref: refB }, { ...noRef, evidence_ref: refA }];
  const { run, requests } = await mockSag(t, () => ({ body: { ...response, sections } }));
  const json = await run("search", "sample", "--json");
  assert.equal(json.code, 0);
  assert.deepEqual(JSON.parse(json.stdout).data.sections, [{ ...section, evidence_ref: refA }, noRef]);
  const human = await run("search", "sample");
  assert.equal(human.code, 0);
  assert.deepEqual(human.stdout.match(/^evidence_ref: .*$/gm), ["evidence_ref: " + refA]);
  assert.equal(requests.length, 2);
});

test("locations and authentication material are not encoded as evidence IDs", async (t) => {
  const rows = [
    { ...section, source_id: "https://example.invalid/api/v1" },
    { ...section, chunk_id: "D:\\mock\\sample.md" },
    { ...section, chunk_id: "/tmp/sample" },
    { ...section, source_id: "Bearer test-only" },
    { ...section, chunk_id: "mock-sag-only" },
  ];
  const { run, requests } = await mockSag(t, () => ({ body: { ...response, sections: rows } }));
  const result = await run("search", "sample", "--json");
  assert.equal(result.code, 0);
  const sections = JSON.parse(result.stdout).data.sections;
  assert.equal(sections.length, rows.length);
  assert.ok(sections.every((row) => !Object.hasOwn(row, "evidence_ref")));
  assert.equal(requests.length, 1);
});

test("missing ID handling keeps SDK validation of other fields and invalid ID types", async (t) => {
  const { run, requests } = await mockSag(t, () => ({ body: {
    ...response, sections: [{ ...section, source_id: 9 }, { heading: "Malformed" }],
  } }));
  const result = await run("search", "sample", "--json");
  assert.equal(result.code, 70);
  assert.equal(JSON.parse(result.stdout).error.code, "INVALID_RESPONSE");
  assert.equal(requests.length, 1);
});
