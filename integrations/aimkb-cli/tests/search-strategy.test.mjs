import assert from "node:assert/strict";
import test from "node:test";
import { mockSag } from "./support/mock-sag.mjs";

const strategies = ["vector", "multi", "multi_es_fast", "multi_jev"];
const capabilities = { search_strategies: strategies, search_strategies_disabled: {} };
const empty = {
  query: "sample", sections: [], events: [], entities: [], relations: [], source_hits: [],
  summary: "", exploration_id: null, stats: {},
};
const discovery = { method: "GET", path: "/api/v1/system/capabilities", body: null };
function search(fields, prefix = "/api/v1") {
  return { method: "POST", path: prefix + "/search",
    body: { query: "sample", save_exploration: false, ...fields } };
}
function output(result, code = 0) {
  assert.equal(result.code, code);
  assert.doesNotMatch(result.stdout + result.stderr, /mock-sag-only|private-message/);
  const json = JSON.parse(result.stdout);
  assert.equal(json.schema, "aimkb.cli.v1");
  assert.equal(json.ok, !code);
  return code ? json.error : json.data;
}

for (const [strategy, topK] of [
  [undefined, 1], ["vector", 1], ["multi", 50], ["multi_es_fast", 1], ["multi_jev", 50],
]) {
  test("search sends " + (strategy ?? "no strategy") + " with normalized scope and top-k " + topK, async (t) => {
    const auth = [];
    const { requests, run } = await mockSag(t, (request, authenticated) => {
      auth.push(authenticated);
      return { body: request.method === "GET" ? capabilities : empty };
    });
    const args = strategy ? ["--strategy", strategy] : [];
    const data = output(await run("search", "  sample  ", "--source", " A ", "B", "A", " ",
      "--top-k", String(topK), ...args, "--json"));
    const post = search({ source_ids: ["A", "B"], top_k: topK, ...(strategy ? { strategy } : {}) });
    const extended = strategy === "multi_es_fast" || strategy === "multi_jev";
    assert.deepEqual(requests, extended ? [discovery, post] : [post]);
    assert.deepEqual(auth, extended ? [false, true] : [true]);
    assert.deepEqual(data, empty);
  });
}

test("query limit counts code points and sends the complete text for SDK and extended strategies", async t => {
  const { requests, run } = await mockSag(t, request => ({
    body: request.method === "GET" ? capabilities : empty,
  }));
  const query = "x".repeat(3999) + "🔧";
  for (const strategy of ["vector", "multi_jev"]) {
    output(await run("search", query, "--strategy", strategy, "--json"));
    assert.deepEqual(requests.at(-1), search({ query, strategy }));
    const count = requests.length;
    const error = output(await run("search", query + "a", "--strategy", strategy, "--json"), 2);
    assert.equal(error.code, "INVALID_ARGUMENT");
    assert.equal(requests.length, count);
  }
});

for (const [name, query, args] of [
  ["blank query", " \t", ["--strategy", "multi_jev"]],
  ["overlong query", "x".repeat(4001), ["--strategy", "multi_jev"]],
  ["empty scope", "sample", ["--strategy", "multi_es_fast", "--source", " ", "\t"]],
  ["top-k 0", "sample", ["--strategy", "multi_es_fast", "--top-k", "0"]],
  ["top-k 51", "sample", ["--strategy", "multi_jev", "--top-k", "51"]],
  ["fractional top-k", "sample", ["--strategy", "multi_jev", "--top-k", "1.5"]],
  ["malformed top-k", "sample", ["--strategy", "vector", "--top-k", "2x"]],
  ["misspelled strategy", "sample", ["--strategy", "multi_jevv"]],
]) {
  test(name + " is rejected locally before discovery", async (t) => {
    const { requests, run } = await mockSag(t, () => ({ body: empty }));
    const error = output(await run("search", query, ...args, "--json"), 2);
    assert.equal(error.code, "INVALID_ARGUMENT");
    assert.deepEqual(requests, []);
  });
}

for (const [strategy, reason, label] of [
  ["multi_es_fast", "vector_provider_lacks_lexical", /BM25/],
  ["multi_jev", "vector_provider_lacks_lexical", /BM25/],
  ["multi_jev", "jev_not_configured", /JEV/],
]) {
  test(strategy + " explicitly disabled by " + reason + " is a configuration error", async (t) => {
    const { requests, run } = await mockSag(t, () => ({ body: {
      search_strategies: ["vector"],
      search_strategies_disabled: { [strategy]: { reason, message: "private-message" } },
    } }));
    const error = output(await run("search", "sample", "--strategy", strategy, "--json"), 11);
    assert.equal(error.code, "SERVICE_NOT_READY");
    assert.equal(error.problemCode, reason);
    assert.equal(error.details.strategy, strategy);
    assert.match(error.message, label);
    assert.deepEqual(requests, [discovery]);
  });
}

test("missing capability fields and no hits do not cause a wider second search", async (t) => {
  const result = { ...empty, stats: { sources: 0 } };
  const { requests, run } = await mockSag(t, ({ method }) => ({
    body: method === "GET" ? { search_strategies: ["vector"] } : result,
  }));
  const data = output(await run("--json", "search", "sample", "--strategy", "multi_jev",
    "--source", " unknown ", "unknown", "a b", "A B"));
  assert.deepEqual(requests, [discovery, search({ strategy: "multi_jev", source_ids: ["unknown", "a b", "A B"] })]);
  assert.deepEqual(data, result);
});

test("the device route reports a JEV configuration error in human mode without probing system routes", async (t) => {
  const basePath = "/client/v1/api";
  const { requests, run } = await mockSag(t, () => ({
    status: 400, body: { error: { code: "jev_not_configured", message: "private-message" } },
  }), { basePath });
  const result = await run("search", "sample", "--strategy", "multi_jev");
  assert.equal(result.code, 11);
  assert.equal(result.stdout, "");
  assert.match(result.stderr, /SERVICE_NOT_READY.*multi_jev.*JEV is not configured/);
  assert.doesNotMatch(result.stderr, /private-message/);
  assert.deepEqual(requests, [search({ strategy: "multi_jev" }, basePath)]);
});

test("an explicit discovery denial does not trigger a search or an identity change", async (t) => {
  const { requests, run } = await mockSag(t, () => ({ status: 403, body: {} }));
  const error = output(await run("search", "sample", "--strategy", "multi_es_fast", "--json"), 21);
  assert.equal(error.code, "PERMISSION_DENIED");
  assert.deepEqual(requests, [discovery]);
});

test("missing capability endpoint preserves server fallback, nested fields and prefixed routes", async (t) => {
  const basePath = "/workspace/api/v1";
  const reply = {
    ...empty,
    stats: { requested_strategy: "multi_es_fast", effective_strategy: "vector", fallback_used: true },
    sections: [{ chunk_id: "C", heading: "Sample", content: "Hit", rank: 1, score: 1,
      source_id: "A", metadata: { page: 2 } }],
    images: [{ id: "example" }],
  };
  const { requests, run } = await mockSag(t, ({ method }) =>
    method === "GET" ? { status: 404 } : { body: reply }, { basePath });
  const result = await run("search", "sample", "--strategy", "multi_es_fast", "--json");
  const evidence_ref = "eyJ2IjoxLCJzb3VyY2VJZCI6IkEiLCJjaHVua0lkIjoiQyJ9";
  assert.deepEqual(output(result), { ...reply, sections: [{ ...reply.sections[0], evidence_ref }] });
  assert.deepEqual(requests, [
    { ...discovery, path: basePath + "/system/capabilities" },
    search({ strategy: "multi_es_fast" }, basePath),
  ]);
});

test("client-v1 keeps JEV ranking fallback even when effective strategy is unchanged", async (t) => {
  const basePath = "/app/client/v1/api";
  const reply = { ...empty, stats: {
    requested_strategy: "multi_jev", effective_strategy: "multi_jev", fallback_used: true,
    ranking: { method: "jev", fallback_reason: "ranking_timeout" },
  } };
  const { requests, run } = await mockSag(t, (_, authenticated) =>
    authenticated ? { body: reply } : { status: 401 }, { basePath });
  const data = output(await run("search", "sample", "--strategy", "multi_jev", "--json"));
  assert.deepEqual(data, reply);
  assert.deepEqual(requests, [search({ strategy: "multi_jev" }, basePath)]);
});

test("an effective strategy change alone does not overwrite fallback_used=false", async (t) => {
  const reply = { ...empty, stats: {
    requested_strategy: "multi_es_fast", effective_strategy: "vector", fallback_used: false,
  } };
  const { requests, run } = await mockSag(t, ({ method }) => ({
    body: method === "GET" ? {} : reply,
  }));
  assert.deepEqual(output(await run("search", "sample", "--strategy", "multi_es_fast", "--json")), reply);
  assert.deepEqual(requests, [discovery, search({ strategy: "multi_es_fast" })]);
});

for (const [status, problemCode, code, exit, strategy = "multi_jev"] of [
  [400, "jev_not_configured", "SERVICE_NOT_READY", 11],
  [400, "vector_provider_lacks_lexical", "SERVICE_NOT_READY", 11],
  [401, "auth_required", "AUTH_REQUIRED", 20],
  [403, "forbidden", "PERMISSION_DENIED", 21],
  [422, "too_many_search_sources", "INVALID_ARGUMENT", 2, "vector"],
  [422, "too_many_search_sources", "INVALID_ARGUMENT", 2],
  [422, "validation_error", "INVALID_RESPONSE", 70],
  [503, "backend_down", "SERVICE_NOT_READY", 11],
]) {
  test(strategy + " reports HTTP " + status + " " + problemCode + " without retry", async (t) => {
    const message = code === "INVALID_ARGUMENT" ? "private-message" : "Rejected";
    const { requests, run } = await mockSag(t, ({ method }) => method === "GET"
      ? { body: capabilities }
      : { status, body: { error: { code: problemCode, message, stage: "retrieve" } } });
    const error = output(await run("search", "sample", "--strategy", strategy, "--source", "A", "B", "--json"), exit);
    assert.equal(error.code, code);
    assert.equal(error.status, status);
    assert.equal(error.problemCode, problemCode);
    if (code === "INVALID_ARGUMENT") assert.match(error.hint, /--source/);
    const post = search({ strategy, source_ids: ["A", "B"] });
    assert.deepEqual(requests, strategy === "vector" ? [post] : [discovery, post]);
  });
}

test("extended strategies still use SDK response validation", async (t) => {
  const { requests, run } = await mockSag(t, ({ method }) => ({
    body: method === "GET" ? {} : { ...empty, sections: [{ rank: "invalid" }] },
  }));
  const error = output(await run("search", "sample", "--strategy", "multi_jev", "--json"), 70);
  assert.equal(error.code, "INVALID_RESPONSE");
  assert.deepEqual(requests, [discovery, search({ strategy: "multi_jev" })]);
});

test("client-v1 search uses the SDK retrieval timeout including response body", async (t) => {
  const profile = {
    apiBasePath: "/client/v1/api", authMode: "device",
    timeouts: { connectionMs: 30000, retrievalMs: 500, uploadMs: 30000, jobWaitMs: 30000 },
  };
  const { requests, run } = await mockSag(t, () => ({ stall: true }), { profile });
  const result = await run("search", "sample", "--strategy", "multi_es_fast", "--json");
  assert.deepEqual(requests, [search({ strategy: "multi_es_fast" }, profile.apiBasePath)]);
  assert.equal(output(result, 10).code, "REQUEST_TIMEOUT");
});
