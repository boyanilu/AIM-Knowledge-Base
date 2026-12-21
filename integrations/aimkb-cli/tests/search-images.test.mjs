import assert from "node:assert/strict";
import test from "node:test";
import { mockSag } from "./support/mock-sag.mjs";

const route = "/sources/A/assets/D1_%E5%9B%BE.pdf.parsed.assets/images/part/figure%201.png";
const query = "?publication=rev%2b1%2Fv%3D%25";
const path = "/api/v1" + route + query;
const image = {
  id: "I1", source_id: "A", source_name: "图册", document_id: "D1",
  heading: "总览", caption: "图 1 结构示意图", image_url: path, score: 0.8,
};
const hit = { source_id: "B", chunk_id: "C1", source_name: "文字库", heading: "文档章节",
  content: "正文片段", score: 0.9, rank: 1 };
const ref = Buffer.from(JSON.stringify({ v: 1, sourceId: "B", chunkId: "C1" })).toString("base64url");
const payload = {
  query: "sample", summary: "摘要", sections: [], images: [image],
  events: [], entities: [], relations: [], source_hits: [], exploration_id: null,
  stats: { requested_strategy: "multi", effective_strategy: "vector", fallback_used: true, has_more: true },
};

// Exercise dist/cli.js. Account for every request, including unexpected
// GET/HEAD requests to the simulated image URLs.
async function setup(t, changes = {}, connection = {}) {
  const data = { ...payload, ...changes };
  const { origin, requests, run } = await mockSag(t, (_, authenticated) =>
    authenticated ? { body: data } : { status: 401 }, connection);
  const base = connection.profile?.apiBasePath ?? connection.basePath ?? "/api/v1";
  async function search(...flags) {
    const before = requests.length;
    const result = await run("search", "sample", "--source", "A", "B", ...flags);
    assert.equal(result.code, 0, result.stdout + result.stderr);
    assert.equal(result.stderr, "");
    assert.deepEqual(requests.slice(before), [{
      method: "POST", path: base + "/search",
      body: { query: "sample", source_ids: ["A", "B"], save_exploration: false },
    }]);
    return result.stdout;
  }
  return { origin, data, search };
}

test("image-only results show actual provenance, caption, heading and the encoded publication URL", async t => {
  const { origin, search } = await setup(t);
  const text = await search();
  assert.match(text, /No text matches returned\./);
  assert.match(text, /Images:\n\[1\] I1/);
  for (const field of ["Source: 图册 (A)", "Document: D1", "Heading: 总览", "Caption: 图 1 结构示意图",
    "URL: " + origin + path]) assert.ok(text.includes(field), field);
  assert.doesNotMatch(text, /evidence_ref|No results|No matches found|read-image/i);
});

test("text and images stay independent and retain their own order, notices and evidence", async t => {
  const { search, origin } = await setup(t, { sections: [hit], images: [
    image, { id: "I2", image_url: "sources/A/assets/p.assets/images/old.jpg" },
  ] });
  const text = await search();
  const [before, photos] = text.split("\n\nImages:\n");
  assert.match(before, /Fallback: yes.*More matches: yes/);
  assert.ok(before.includes("[文字库] 文档章节\n正文片段\nevidence_ref: " + ref));
  assert.doesNotMatch(before, /图册|图 1/);
  assert.ok(photos.indexOf("[1] I1") < photos.indexOf("[2] I2"));
  assert.doesNotMatch(photos, /文字库|文档章节|evidence_ref|正文片段/);
  const second = photos.split("[2] I2")[1];
  assert.ok(second.includes("URL: " + origin + "/api/v1/sources/A/assets/p.assets/images/old.jpg"));
  assert.doesNotMatch(second, /Source:|Document:|Caption:|Heading:|publication|unknown/i);
});

test("no images leaves the previous text output alone, quiet stays summary-only", async t => {
  for (const images of [[], undefined, null]) {
    const { search } = await setup(t, { sections: [hit], images });
    const text = await search();
    assert.ok(text.endsWith("evidence_ref: " + ref + "\n"));
    assert.doesNotMatch(text, /Images:|URL:/);
  }
  const withImages = await setup(t);
  assert.equal(await withImages.search("--quiet"), "摘要\n");
});

test("missing caption and optional identifiers produce no invented fields", async t => {
  const { search } = await setup(t, { images: [
    { image_url: path, source_name: null, source_id: "A", heading: "图样", caption: "   " },
    { image_url: path, source_name: "资料库", caption: "仅图注", document_id: null, heading: 7 },
  ] });
  const text = await search();
  const [first, second] = text.split("[2]");
  assert.match(first, /Source: A\n/);
  assert.match(first, /Heading: 图样/);
  assert.doesNotMatch(first, /Caption:/);
  assert.match(second, /Source: 资料库\n/);
  assert.match(second, /Caption: 仅图注/);
  assert.doesNotMatch(second, /Heading:/);
  assert.doesNotMatch(text, /Document:|unknown|untitled|undefined|null/i);
});

for (const connection of [{}, { basePath: "/app/api/v1" }, { profile: { apiBasePath: "/team/kb/api/v1" } }]) {
  const base = connection.basePath ?? connection.profile?.apiBasePath ?? "/api/v1";
  test("resolve relative and same-origin URLs once under " + base, async t => {
    const { data, origin, search } = await setup(t, {}, connection);
    const expected = origin + base + route + query;
    const urls = [
      path, path.slice(1), route + query, route.slice(1) + query, "." + route + query,
      base + route + query, base.slice(1) + route + query, expected, origin + path,
    ];
    data.images = urls.map(image_url => ({ ...image, image_url }));
    const text = await search();
    const shown = Array.from(text.matchAll(/^\s*URL: (.+)$/gm), m => m[1]);
    assert.deepEqual(shown, urls.map(() => expected));
    assert.doesNotMatch(text, /%252b|\/api\/v1\/api\/v1/);
  });
}

test("raw Chinese paths are usable, pre-escaped octets and publication are not re-encoded", async t => {
  const source = "图库";
  const raw = "/api/v1/sources/图库/assets/报告.assets/images/子目录/图 2.webp?publication=样本%2B1%2f%3d";
  const { origin, search } = await setup(t, { images: [{ source_id: source, image_url: raw }] });
  assert.ok((await search()).includes("URL: " + origin + encodeURI(raw.split("?")[0])
    + "?publication=" + encodeURIComponent("样本") + "%2B1%2f%3d"));
});

test("JSON preserves server image URLs and extensions, evidence references, stats and nested fields", async t => {
  const { data, origin, search } = await setup(t, { sections: [hit], extra: { foo: [1, "2"] } });
  data.images = [image, { ...image, image_url: origin + path, extra: { page: 2, note: "外部字段" } },
    { image_url: "../bad.png" }, { id: "missing" }, null];
  assert.deepEqual(JSON.parse(await search("--json")), {
    schema: "aimkb.cli.v1", ok: true, data: { ...data, sections: [{ ...hit, evidence_ref: ref }] },
  });
});

test("invalid, ambiguous and off-origin URLs are marked individually and never echoed as usable links", async t => {
  const { data, origin, search } = await setup(t);
  const invalid = [
    null, " ", 2, "/sample.png", "file:///C:/private.png", "//outside.invalid" + path,
    "https://outside.invalid" + path, origin.replace("http:", "https:") + path,
    origin.replace("://", "://user:secret@") + path, path + "#fragment", path + "&token=secret",
    path + "&publication=other", path + "%ZZ", path.replace("figure", "%FF"), path.replace("/A/", "/B/"),
    path.replace("/part/", "/../"), path.replace("/part/", "/%2e%2e/"), path.replace("/part/", "/x%2Fy/"),
    path.replace("/part/", "/part\\/"), path.replace("part", "part\nfake"), path.replace(".png", ".txt"),
    "/api/v1" + path, "/other/api/v1" + route, path.replace(".assets", ".tmp"),
    route + "?publication=", route + "?publication=%20+", route + "?publication=%0aX",
  ];
  data.images = [null, { id: "broken" }, ...invalid.map(image_url => ({ source_id: "A", image_url })), image];
  const text = await search();
  assert.equal(text.match(/URL unavailable:/g)?.length, invalid.length + 2);
  assert.doesNotMatch(text, /secret|outside\.invalid|private\.png|fake/);
  assert.match(text, /different origin/);
  assert.match(text, /image source does not match/);
  assert.deepEqual(text.match(/https?:\/\/\S+/g), [origin + path]);
});

test("extended search preserves the top-k notice and only does its existing capability check and search", async t => {
  const api = "/lab/api/v1";
  const { run, requests, origin } = await mockSag(t, req => ({ body: req.method === "GET"
    ? { search_strategies: ["multi_jev"], search_strategies_disabled: {} }
    : { ...payload, images: ["jpeg", "JPG", "PNG", "gif", "webp", "svg", "bmp"].map(ext => ({
      image_url: route.replace(".png", "." + ext) + "?publication=p+q%2B1",
    })) } }), { basePath: api });
  const result = await run("search", "sample", "--strategy", "multi_jev", "--top-k", "50");
  assert.equal(result.code, 0);
  assert.match(result.stdout, /maximum of 50/);
  const urls = Array.from(result.stdout.matchAll(/^  URL: (.+)$/gm), m => m[1]);
  assert.deepEqual(urls, ["jpeg", "JPG", "PNG", "gif", "webp"].map(ext =>
    origin + api + route.replace(".png", "." + ext) + "?publication=p+q%2B1"));
  assert.equal(result.stdout.match(/URL unavailable: unsupported image file type/g)?.length, 2);
  assert.deepEqual(requests, [
    { method: "GET", path: api + "/system/capabilities", body: null },
    { method: "POST", path: api + "/search",
      body: { query: "sample", top_k: 50, strategy: "multi_jev", save_exploration: false } },
  ]);
});

test("client-v1 marks the missing asset route without switching identities or probing legacy", async t => {
  const profile = { apiBasePath: "/app/client/v1/api", authMode: "device" };
  const { search, data } = await setup(t, {}, { profile });
  const text = await search();
  assert.match(text, /Caption: 图 1 结构示意图/);
  assert.match(text, /URL unavailable: .*client-v1/i);
  assert.doesNotMatch(text, /https?:\/\//);
  assert.deepEqual(JSON.parse(await search("--json")).data, data);
});
