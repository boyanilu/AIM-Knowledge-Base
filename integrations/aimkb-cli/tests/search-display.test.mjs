import assert from "node:assert/strict";
import test from "node:test";
import { mockSag } from "./support/mock-sag.mjs";

const hit = {
  source_id: "A", source_name: "Sample library", chunk_id: "C1",
  heading: "Overview", content: "Sample excerpt", score: 0.9, rank: 1, metadata: { page: 3 },
};
const image = {
  id: "I1", source_id: "A", document_id: "D1", image_url: "/sample.png",
  caption: "Sample image", heading: "Overview", score: 0.8,
};
const reply = {
  query: "sample", summary: "Sample summary", sections: [hit], images: [],
  events: [], entities: [], relations: [], source_hits: [], exploration_id: null, stats: {},
};

async function search(t, result, { topK, flags = [] } = {}) {
  const { requests, run } = await mockSag(t, () => ({ body: result }));
  const args = topK === undefined ? [] : ["--top-k", String(topK)];
  const output = await run("search", "sample", "--source", "A", ...args, ...flags);
  assert.equal(output.code, 0);
  assert.equal(output.stderr, "");
  assert.deepEqual(requests, [{
    method: "POST", path: "/api/v1/search", body: {
      query: "sample", source_ids: ["A"], save_exploration: false,
      ...(topK === undefined ? {} : { top_k: topK }),
    },
  }]);
  return output.stdout;
}

test("truncation and fallback are visible alongside the original summary and text", async (t) => {
  const text = await search(t, { ...reply, stats: {
    requested_strategy: "multi", effective_strategy: "vector", fallback_used: true, has_more: true,
  } }, { topK: 1 });
  assert.match(text, /Requested strategy: multi\b/);
  assert.match(text, /Effective strategy: vector\b/);
  assert.match(text, /Fallback: yes/);
  assert.match(text, /More matches: yes/);
  assert.match(text, /truncated.*narrow.*raise --top-k.*50/i);
  assert.doesNotMatch(text, /next page|cursor|offset|read-chunk/i);
  assert.match(text, /Sample summary\n\n\[Sample library\] Overview\nSample excerpt/);
});

for (const limitFrom of ["command", "server"]) {
  test("at the " + limitFrom + " limit of 50, only suggest narrowing the search", async (t) => {
    const stats = { has_more: true, ...(limitFrom === "server" ? { requested_top_k: 50 } : {}) };
    const text = await search(t, { ...reply, stats }, limitFrom === "command" ? { topK: 50 } : {});
    assert.match(text, /truncated.*50.*narrow/i);
    assert.doesNotMatch(text, /raise|increase|next page/i);
  });
}

test("a full result set and different strategies do not override explicit false flags", async (t) => {
  const text = await search(t, { ...reply, stats: {
    requested_strategy: "multi_es_fast", effective_strategy: "vector",
    fallback_used: false, has_more: false,
  } }, { topK: 1 });
  assert.match(text, /Requested strategy: multi_es_fast/);
  assert.match(text, /Effective strategy: vector/);
  assert.match(text, /Fallback: no\b/);
  assert.match(text, /More matches: no\b/);
  assert.doesNotMatch(text, /truncated|--top-k|not reported/i);
});

test("JEV scoring fallback is visible even if the strategy name did not change", async (t) => {
  const text = await search(t, { ...reply, stats: {
    requested_strategy: "multi_jev", effective_strategy: "multi_jev",
    fallback_used: true, has_more: false, ranking: { fallback_reason: "ranking_timeout" },
  } });
  assert.match(text, /Effective strategy: multi_jev/);
  assert.match(text, /Fallback: yes/);
  assert.match(text, /JEV scoring/i);
  assert.doesNotMatch(text, /--top-k|vector/);
});

test("an older service with no flags does not imply complete results or no fallback", async (t) => {
  const text = await search(t, reply, { topK: 1 });
  assert.match(text, /not reported/i);
  assert.match(text, /Sample excerpt/);
  assert.doesNotMatch(text, /Fallback: (yes|no)\b|More matches: (yes|no)\b|--top-k/);
});

test("missing effective strategy and non-boolean flags are not guessed", async (t) => {
  const text = await search(t, { ...reply, stats: {
    requested_strategy: "multi", has_more: "false", fallback_used: 0, multimodal_fallback_used: true,
  } });
  assert.match(text, /Requested strategy: multi\b/);
  assert.match(text, /Effective strategy: not reported/);
  assert.match(text, /Fallback: not reported/);
  assert.match(text, /More matches: not reported/);
  assert.doesNotMatch(text, /--top-k/);
});

test("empty search with no eligible sources is not a blank terminal line", async (t) => {
  const text = await search(t, { ...reply, summary: "", sections: [], stats: { sources: 0 } });
  assert.match(text, /No text matches returned/);
  assert.match(text, /not reported/i);
  assert.doesNotMatch(text, /--top-k|Fallback: no\b|More matches: no\b/);
});

test("no text with image hits still shows available search status", async (t) => {
  const text = await search(t, {
    ...reply, sections: [], images: [image], stats: { effective_strategy: "vector", has_more: true },
  });
  assert.match(text, /No text matches returned/);
  assert.match(text, /Sample summary/);
  assert.match(text, /Effective strategy: vector/);
  assert.match(text, /More matches: yes/);
  assert.doesNotMatch(text, /No results|No matches found/i);
});

for (const [label, data] of [
  ["complete", {
    ...reply, images: [image], extra: { field: "from server" }, stats: {
      requested_strategy: "multi_jev", effective_strategy: "multi_jev", has_more: true,
      fallback_used: true, ranking: { method: "jev", fallback_reason: "ranking_timeout" },
    },
  }],
  ["false flags", { ...reply, stats: { has_more: false, fallback_used: false } }],
  ["missing flags", { ...reply, sections: [], images: [image], stats: { sources: 0 } }],
]) {
  test("--json keeps the existing envelope and all original fields for " + label, async (t) => {
    const text = await search(t, data, { flags: ["--json"] });
    const evidence_ref = "eyJ2IjoxLCJzb3VyY2VJZCI6IkEiLCJjaHVua0lkIjoiQzEifQ";
    const sections = data.sections.map((section) => ({ ...section, evidence_ref }));
    assert.deepEqual(JSON.parse(text), { schema: "aimkb.cli.v1", ok: true, data: { ...data, sections } });
  });
}

test("--quiet stays summary-only even for truncated results", async (t) => {
  const text = await search(t, { ...reply, stats: { has_more: true, fallback_used: true } },
    { flags: ["--quiet"] });
  assert.equal(text, "Sample summary\n");
});
