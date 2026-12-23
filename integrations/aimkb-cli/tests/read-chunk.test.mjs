import assert from "node:assert/strict";
import test from "node:test";
import { mockSag } from "./support/mock-sag.mjs";

const ref = "eyJ2IjoxLCJzb3VyY2VJZCI6IkEiLCJjaHVua0lkIjoiQzEifQ";
const byId = ["--source", "A", "--chunk", "C1"];
const byRef = ["--evidence-ref", ref];
const path = "/api/v1/sources/A/chunks/C1";
const request = { method: "GET", path, body: null };
const image = "![图 1](/api/v1/sources/A/assets/D/images/plot.png?publication=p%2B1%3D)";
const chunk = {
  source_id: "A", chunk_id: "C1", source_name: "样本库", heading: "图表", rank: 3,
  content: " 甲🙂\r\n乙\n" + image + "\n ", publication: "p+1=", publication_id: "p+1=",
};

function output(result, code = 0, failure) {
  assert.equal(result.code, code, (result.stdout + result.stderr).slice(0, 500));
  assert.doesNotMatch(result.stdout + result.stderr, /mock-sag-only|sensitive-detail|unverified-body/i);
  const json = JSON.parse(result.stdout);
  assert.equal(json.schema, "aimkb.cli.v1");
  assert.equal(json.ok, code === 0);
  if (!code) return json.data;
  assert.equal(json.error.code, failure);
  assert.ok(!("data" in json));
  return json.error;
}

test("search -> ref and search -> IDs return the same complete authenticated chunk, without fetching images", async t => {
  const search = {
    query: "sample", sections: [{ source_id: "A", chunk_id: "C1", heading: "图表",
      content: "excerpt", rank: 3, score: 0.8 }],
    events: [], entities: [], relations: [], source_hits: [], summary: "", exploration_id: null, stats: {},
  };
  const { run, requests } = await mockSag(t, (req, authenticated) => {
    if (!authenticated) return { status: 401 };
    return { body: req.method === "POST" ? search : { ...chunk, debug: "sensitive-detail" } };
  });
  const [hit] = output(await run("search", "sample", "--source", "A", "--json")).sections;
  assert.equal(hit.evidence_ref, ref);
  const fromRef = output(await run("read-chunk", "--evidence-ref", hit.evidence_ref, "--json"));
  const fromIds = output(await run("read-chunk", "--source", hit.source_id, "--chunk", hit.chunk_id, "--json"));
  assert.deepEqual(fromRef, fromIds);
  assert.deepEqual(fromRef, { ...chunk, evidence_ref: ref, title: "图表 (C1)", offset: 0,
    total_chars: Array.from(chunk.content).length, max_chars: 40000 });
  assert.deepEqual(requests, [
    { method: "POST", path: "/api/v1/search", body: { query: "sample", source_ids: ["A"], save_exploration: false } },
    request, request,
  ]);
});

test("code point pages reassemble Chinese, emoji, CRLF, combining marks and Markdown exactly", async t => {
  const content = "一二🙂\r\n甲𠮷e\u0301\n" + image + "\n🙃";
  const { run, requests } = await mockSag(t, () => ({ body: { ...chunk, content } }));
  const points = Array.from(content);
  let joined = "";
  const size = 11;
  for (let i = 0; i < points.length; i += size) {
    const data = output(await run("read-chunk", ...byRef, "--offset", String(i), "--max-chars", String(size), "--json"));
    assert.equal(data.offset, i);
    assert.equal(data.total_chars, points.length);
    assert.equal(data.content, points.slice(i, i + size).join(""));
    joined += data.content;
    if (i + size < points.length) assert.equal(data.next_offset, i + size);
    else assert.ok(!("next_offset" in data));
  }
  assert.equal(joined, content);
  assert.deepEqual(requests, Array(Math.ceil(points.length / size)).fill(request));
});

test("40000 default is also a ceiling, with a supplementary character at the boundary", async t => {
  const first = "字".repeat(39999) + "🙂";
  const { run } = await mockSag(t, () => ({ body: { ...chunk, content: first + "末" } }));
  for (const args of [[], ["--max-chars", "90000"]]) {
    const data = output(await run("read-chunk", ...byId, ...args, "--json"));
    assert.equal(data.content, first);
    assert.equal(data.total_chars, 40001);
    assert.equal(data.next_offset, 40000);
  }
  const last = output(await run("read-chunk", ...byRef, "--offset", "40000", "--json"));
  assert.equal(last.content, "末");
  assert.ok(!("next_offset" in last));
});

test("client-v1 profile limits each page and can be narrowed per call", async t => {
  const profile = { apiBasePath: "/app/client/v1/api", authMode: "device", defaults: { maxReadChars: 3 } };
  const { run, requests } = await mockSag(t, (_, authenticated) => authenticated
    ? { body: { sourceId: "A", chunkId: "C1", text: "你😀\n好", sourceName: "样本库" } }
    : { status: 401 }, { profile });
  for (const [args, size] of [[[], 3], [["--max-chars", "10"], 3], [["--max-chars", "1"], 1]]) {
    const page = output(await run("read-chunk", ...byRef, ...args, "--json"));
    assert.equal(page.content, size === 1 ? "你" : "你😀\n");
    assert.equal(page.next_offset, size);
    assert.equal(page.max_chars, size);
    assert.equal(page.title, "样本库 (C1)");
  }
  output(await run("read-chunk", "--source", "A", "--chunk", "C.1", "--json"), 2, "INVALID_ARGUMENT");
  assert.deepEqual(requests, Array(3).fill({ ...request, path: "/app/client/v1/api/sources/A/chunks/C1" }));
});

test("the profile ceiling can be raised to 200000, invalid limits fail before the GET", async t => {
  for (const maxReadChars of [200000, 0, 200001, 1.5]) {
    const { run, requests } = await mockSag(t, () => ({ body: chunk }),
      { profile: { defaults: { maxReadChars } } });
    const result = await run("read-chunk", ...byId, "--json");
    if (maxReadChars === 200000) {
      assert.equal(output(result).max_chars, maxReadChars);
      assert.deepEqual(requests, [request]);
    } else {
      output(result, 50, "CONFIG_CONFLICT");
      assert.deepEqual(requests, []);
    }
  }
});

test("legacy prefix and opaque Unicode IDs are encoded as individual segments", async t => {
  const source = "甲 库";
  const id = "节#🙂?a+b";
  const { run, requests } = await mockSag(t, () => ({ body: { source_id: source, chunk_id: id, content: "文" } }),
    { basePath: "/app/api/v1/" });
  const data = output(await run("read-chunk", "--source", source, "--chunk", id, "--json"));
  assert.equal(data.title, source + "/" + id);
  assert.deepEqual(output(await run("read-chunk", "--evidence-ref", data.evidence_ref, "--json")), data);
  assert.deepEqual(requests, Array(2).fill({ ...request, path:
    "/app/api/v1/sources/" + encodeURIComponent(source) + "/chunks/" + encodeURIComponent(id) }));
});

test("empty content, exact end and beyond end succeed without advancing", async t => {
  let content = "";
  const { run } = await mockSag(t, () => ({ body: { ...chunk, content } }));
  for (const offset of [0, 2, 10]) {
    if (offset) content = "甲🙂";
    const data = output(await run("read-chunk", ...byId, "--offset", String(offset), "--json"));
    assert.equal(data.content, "");
    assert.equal(data.offset, offset);
    assert.equal(data.total_chars, offset === 0 ? 0 : 2);
    assert.ok(!("next_offset" in data));
  }
});

test("human continuation is executable, terminal page has no hint and quiet emits only text", async t => {
  const { run } = await mockSag(t, () => ({ body: { ...chunk, content: "甲🙂乙\n" } }));
  const first = await run("read-chunk", ...byId, "--max-chars", "2");
  assert.equal(first.code, 0);
  assert.match(first.stdout, /offset 0 \/ 4 code points[\s\S]*甲🙂/);
  const next = "read-chunk --evidence-ref " + ref + " --offset 2 --max-chars 2";
  assert.ok(first.stdout.includes("aimkb " + next));
  const last = await run(...next.split(" "));
  assert.equal(last.code, 0);
  assert.match(last.stdout, /乙/);
  assert.doesNotMatch(last.stdout, /Continue|--offset/);
  const quiet = await run("read-chunk", ...byId, "--max-chars", "2", "--quiet");
  assert.equal(quiet.stdout, "甲🙂");
  assert.match((await run("read-chunk", ...byId, "--offset", "4")).stdout, /End of chunk/);
});

test("continuation retains an explicit profile or tells the user to keep the same URL", async t => {
  const { run, requests, origin } = await mockSag(t, () => ({ body: chunk }),
    { profile: { apiBasePath: "/app/api/v1", defaults: { maxReadChars: 2 } } });
  const selected = await run("--profile", "mock", "read-chunk", ...byId);
  assert.equal(selected.code, 0);
  const command = "--profile mock read-chunk --evidence-ref " + ref + " --offset 2 --max-chars 2";
  assert.ok(selected.stdout.includes("aimkb " + command));
  assert.equal(output(await run(...command.split(" "), "--json")).content, "🙂\r");
  const direct = await run("--url", origin, "read-chunk", ...byId, "--max-chars", "2");
  assert.equal(direct.code, 0);
  assert.match(direct.stdout, /same --url.*--offset 2 --max-chars 2/);
  assert.ok(!direct.stdout.includes(origin));
  assert.deepEqual(requests.map(r => r.path), ["/app" + path, "/app" + path, path]);
});

test("mixed or incomplete selectors, invalid refs and unsafe paths are rejected without a request", async t => {
  const { run, requests } = await mockSag(t, () => ({ body: chunk }));
  const unsafeRef = Buffer.from(JSON.stringify({ v: 1, sourceId: "A", chunkId: ".." })).toString("base64url");
  for (const args of [
    [], ["--source", "A"], ["--chunk", "C1"], [...byRef, ...byId],
    [...byRef, "--source", "A"], [...byRef, "--chunk", "C1"], ["--evidence-ref", ref + "="],
    ["--evidence-ref", unsafeRef], ["--evidence-ref", ""], ["--source", " ", "--chunk", "C1"],
    ["--source", "A", "--chunk", ""], ["--source", "A", "--chunk", "a/b"],
    ["--source", ".", "--chunk", "C1"], ["--source", "A", "--chunk", "https://example.invalid"],
  ]) output(await run("read-chunk", ...args, "--json"), 2, "INVALID_ARGUMENT");
  assert.deepEqual(requests, []);
});

test("strict integer bounds before I/O", async t => {
  const { run, requests } = await mockSag(t, () => ({ body: chunk }));
  for (const flag of ["--offset", "--max-chars"]) {
    for (const value of ["-1", "0.2", "2a", "1e2", " ", "9007199254740992"]) {
      output(await run("read-chunk", ...byId, flag, value, "--json"), 2, "INVALID_ARGUMENT");
    }
  }
  output(await run("read-chunk", ...byRef, "--max-chars", "0", "--json"), 2, "INVALID_ARGUMENT");
  assert.deepEqual(requests, []);
});

test("reject wrong, absent or contradictory identities and malformed content without leaking it", async t => {
  let body;
  const { run, requests } = await mockSag(t, () => ({ body }));
  const privateChunk = { ...chunk, content: "unverified-body" };
  const bad = [
    { source_id: "B" }, { chunk_id: "C2" }, { source_id: undefined }, { chunk_id: undefined },
    { sourceId: "B" }, { chunkId: "C2" }, { content: null }, { content: undefined }, { content: 7 },
  ];
  for (const changes of bad) {
    body = { ...privateChunk, ...changes };
    output(await run("read-chunk", ...byRef, "--json"), 70, "INVALID_RESPONSE");
  }
  assert.deepEqual(requests, Array(bad.length).fill(request));
});

for (const [status, exit, code] of [
  [401, 20, "AUTH_REQUIRED"], [403, 21, "PERMISSION_DENIED"],
  [404, 30, "RESOURCE_NOT_FOUND"], [410, 30, "RESOURCE_NOT_FOUND"],
  [429, 10, "RATE_LIMITED"], [503, 11, "SERVICE_NOT_READY"],
]) {
  test("HTTP " + status + " does not retry or expose diagnostics", async t => {
    const { run, requests } = await mockSag(t, () => ({ status, body: { detail: "sensitive-detail" } }));
    const error = output(await run("read-chunk", ...byRef, "--json"), exit, code);
    assert.equal(error.status, status);
    if (status === 404 || status === 410) assert.match(error.hint, /aimkb search/);
    else if (status === 401) assert.match(error.hint, /^Run aimkb auth login for the same SAG connection\./);
    else assert.equal(error.hint, undefined);
    assert.deepEqual(requests, [request]);
  });
}

test("human output suggests searching again for an expired reference", async t => {
  const { run, requests } = await mockSag(t, () => ({ status: 404, body: { detail: "sensitive-detail" } }));
  const result = await run("read-chunk", ...byRef);
  assert.equal(result.code, 30);
  assert.match(result.stderr, /aimkb search/);
  assert.doesNotMatch(result.stdout + result.stderr, /sensitive-detail|mock-sag-only/);
  assert.deepEqual(requests, [request]);
});

test("an unavailable client-v1 route is not treated as an expired reference", async t => {
  const profile = { authMode: "device", apiBasePath: "/client/v1/api" };
  const { run, requests } = await mockSag(t, () => ({ status: 404,
    body: { error: "route_not_allowed", detail: "sensitive-detail" } }), { profile });
  const error = output(await run("read-chunk", ...byId, "--json"), 30, "RESOURCE_NOT_FOUND");
  assert.equal(error.problemCode, "route_not_allowed");
  assert.doesNotMatch(error.message, /expired/);
  assert.equal(error.hint, undefined);
  assert.deepEqual(requests, [{ ...request, path: "/client/v1/api/sources/A/chunks/C1" }]);
});

test("do not follow redirects, and bound response body time by the profile timeout", async t => {
  const profile = { timeouts: { connectionMs: 500, retrievalMs: 2000, uploadMs: 2000, jobWaitMs: 2000 } };
  let status;
  const { run, requests } = await mockSag(t, () => status ? { stall: true, status } :
    { status: 302, headers: { location: "/another" } }, { profile });
  output(await run("read-chunk", ...byId, "--json"), 10, "NETWORK_UNREACHABLE");
  for (status of [200, 404]) {
    output(await run("read-chunk", ...byId, "--json"), 10, "REQUEST_TIMEOUT");
  }
  assert.deepEqual(requests, [request, request, request]);
});

test("existing read still requests document lines starting at one via the SDK", async t => {
  const body = { document_id: "D", filename: "notes.md", offset: 1, limit: 1, total_lines: 2, lines: ["第一行\n"] };
  const { run, requests } = await mockSag(t, () => ({ body }));
  const args = ["read", "D", "--source", "A", "--offset", "1", "--limit", "1"];
  assert.deepEqual(output(await run(...args, "--json")), body);
  const human = await run(...args);
  assert.equal(human.code, 0);
  assert.equal(human.stdout, "notes.md · lines 1-1 / 2\n第一行\n");
  assert.deepEqual(requests, Array(2).fill({ ...request, path: "/api/v1/sources/A/documents/D/read?offset=1&limit=1" }));
});

test("integer options reject partial numbers and invalid bounds before any request", async t => {
  const { run, requests, origin } = await mockSag(t, () => ({ status: 500 }));
  const read = ["read", "D", "--source", "A"];
  const grep = ["grep", "term", "--source", "A", "--limit"];
  for (const args of [
    [...read, "--offset", "1.9"], [...read, "--offset", "0"], [...read, "--limit", "501"],
    [...grep, "10x"], [...grep, "101"],
    ["profile", "add", "work", origin, "--timeout", "3000ms"],
    ["job", "wait", "J", "--interval", "1e3"],
  ]) output(await run(...args, "--json"), 2, "INVALID_ARGUMENT");
  assert.deepEqual(requests, []);
});
