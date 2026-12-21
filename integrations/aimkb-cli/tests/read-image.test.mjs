import assert from "node:assert/strict";
import { writeFileSync } from "node:fs";
import { mkdtemp, readFile, readdir, rmdir, unlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join, relative } from "node:path";
import test from "node:test";
import { mockSag } from "./support/mock-sag.mjs";

// Fixed 3 x 2 solid-colour fixtures. Tests do not require a codec, DSH or a real profile.
const samples = {
  png: Buffer.from("iVBORw0KGgoAAAANSUhEUgAAAAMAAAACCAIAAAASFvFNAAAACXBIWXMAAAPoAAAD6AG1e1JrAAAAEElEQVR4nGMQDp8NQQxwFgA6EAYfBIyzUAAAAABJRU5ErkJggg==", "base64"),
  jpg: Buffer.from("/9j/2wBDAAYEBQYFBAYGBQYHBwYIChAKCgkJChQODwwQFxQYGBcUFhYaHSUfGhsjHBYWICwgIyYnKSopGR8tMC0oMCUoKSj/2wBDAQcHBwoIChMKChMoGhYaKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCj/wAARCAACAAMDASIAAhEBAxEB/8QAFQABAQAAAAAAAAAAAAAAAAAAAAf/xAAUEAEAAAAAAAAAAAAAAAAAAAAA/8QAFAEBAAAAAAAAAAAAAAAAAAAABv/EABQRAQAAAAAAAAAAAAAAAAAAAAD/2gAMAwEAAhEDEQA/AJuAZiL/2Q==", "base64"),
  gif: Buffer.from("R0lGODlhAwACAIAAAExpcRNXmyH5BAUAAAAALAAAAAADAAIAAAICjF8AOw==", "base64"),
  webp: Buffer.from("UklGRjgAAABXRUJQVlA4ICwAAADQAQCdASoDAAIAAUAmJaACdLoB+AADsAD+899n/nEsdTu6D//mCV+QblQAAA==", "base64"),
  lossless: Buffer.from("UklGRh4AAABXRUJQVlA4TBEAAAAvAkAAAAfQq050s/+BiOh/AAA=", "base64"),
  progressive: Buffer.from("/9j/2wBDAAYEBQYFBAYGBQYHBwYIChAKCgkJChQODwwQFxQYGBcUFhYaHSUfGhsjHBYWICwgIyYnKSopGR8tMC0oMCUoKSj/2wBDAQcHBwoIChMKChMoGhYaKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCj/wgARCAACAAMDASIAAhEBAxEB/8QAFQABAQAAAAAAAAAAAAAAAAAAAAb/xAAUAQEAAAAAAAAAAAAAAAAAAAAF/9oADAMBAAIQAxAAAAGbDJH/xAAUEAEAAAAAAAAAAAAAAAAAAAAA/9oACAEBAAEFAn//xAAUEQEAAAAAAAAAAAAAAAAAAAAA/9oACAEDAQE/AX//xAAUEQEAAAAAAAAAAAAAAAAAAAAA/9oACAECAQE/AX//xAAUEAEAAAAAAAAAAAAAAAAAAAAA/9oACAEBAAY/An//xAAUEAEAAAAAAAAAAAAAAAAAAAAA/9oACAEBAAE/IX//2gAMAwEAAgADAAAAEAv/xAAUEQEAAAAAAAAAAAAAAAAAAAAA/9oACAEDAQE/EH//xAAUEQEAAAAAAAAAAAAAAAAAAAAA/9oACAECAQE/EH//xAAUEAEAAAAAAAAAAAAAAAAAAAAA/9oACAEBAAE/EH//2Q==", "base64"),
};
const api = "/api/v1";
const route = "/sources/A/assets/D_%E5%9B%BE.pdf.parsed.assets/images/part/figure%201.png";
const query = "?publication=rev%2b1%2Fv%3D%25";
const url = api + route + query;
const png = { headers: { "Content-Type": "image/png" }, body: samples.png };
const cap = 50 * 1024 * 1024;
const get = path => ({ method: "GET", path, body: null });

async function rig(t, connection = {}) {
  const directory = await mkdtemp(join(tmpdir(), "sag-image-test-"));
  const dest = join(directory, "测试 结果.png");
  t.after(async () => {
    for (const name of await readdir(directory)) await unlink(join(directory, name));
    await rmdir(directory);
  });
  const state = { reply: () => png };
  const mock = await mockSag(t, (request, authenticated) =>
    authenticated ? state.reply(request) : { status: 401 }, connection);
  const read = (resource = url, path = dest) =>
    mock.run("read-image", "--url", resource, "--dest", path, "--json");
  return { ...mock, state, read, directory, dest };
}

function envelope(result, code = 0, expected) {
  assert.doesNotMatch(result.stdout + result.stderr, /mock-sag-only|private-detail|authorization|Bearer |access_token/i);
  assert.equal(result.code, code, (result.stdout + result.stderr).slice(0, 480));
  const json = JSON.parse(result.stdout);
  assert.equal(json.schema, "aimkb.cli.v1");
  assert.equal(json.ok, code === 0);
  if (!code) return json.data;
  assert.ok(!("data" in json));
  assert.equal(json.error.code, expected);
  return json.error;
}

test("same-origin GET returns only metadata, with the encoded publication and exact file bytes", async t => {
  const { run, home, origin, requests, directory, dest } = await rig(t);
  const data = envelope(await run("--json", "read-image", "--dest", relative(home, dest), "--url", origin + url));
  assert.deepEqual(data, {
    path: dest, media_type: "image/png", bytes: samples.png.length,
    source_id: "A", name: "figure 1.png", image_url: origin + url,
  });
  assert.deepEqual(await readFile(data.path), samples.png);
  assert.deepEqual(await readdir(directory), ["测试 结果.png"]);
  assert.deepEqual(requests, [get(url)]);
});

test("search URL and Markdown link from read-chunk both produce the original under a proxy prefix", async t => {
  const base = "/team/api/v1";
  const { state, run, read, requests, directory, dest, origin } = await rig(t, { basePath: base });
  state.reply = ({ path }) => {
    if (path === base + "/search") return { body: {
      query: "illustration", sections: [], images: [{ id: "I1", source_id: "A", image_url: url }],
      summary: "", events: [], entities: [], relations: [], source_hits: [], exploration_id: null, stats: {},
    } };
    if (path === base + "/sources/A/chunks/C1") return { body: {
      source_id: "A", chunk_id: "C1", content: "![图 1](" + url + ")",
    } };
    return png;
  };
  const search = await run("search", "illustration");
  assert.equal(search.code, 0);
  const absolute = search.stdout.match(/^\s*URL: (\S+)/m)[1];
  assert.equal(absolute, origin + base + route + query);
  const chunk = envelope(await run("read-chunk", "--source", "A", "--chunk", "C1", "--json"));
  const relativeUrl = chunk.content.match(/\]\(([^)]+)\)/)[1];
  const a = envelope(await read(absolute));
  const b = envelope(await read(relativeUrl, join(directory, "second.png")));
  assert.equal(a.path, dest);
  assert.equal(a.image_url, b.image_url);
  assert.deepEqual(await readFile(a.path), samples.png);
  assert.deepEqual(await readFile(b.path), samples.png);
  assert.deepEqual(requests.map(r => r.path), [base + "/search", base + "/sources/A/chunks/C1",
    base + route + query, base + route + query]);
});

test("root --url selects the server only before read-image, flags and equals form still work", async t => {
  const { run, origin, requests, directory, dest } = await rig(t);
  const base = origin + "/proxy/api/v1";
  const human = await run("--url", base, "read-image", "--url=" + url, "--dest", dest, "--output", "human");
  assert.equal(human.code, 0, human.stderr);
  assert.ok(human.stdout.includes(dest));
  assert.ok(human.stdout.includes(base + route + query));
  assert.match(human.stdout, /image\/png.+bytes/);
  const other = join(directory, "other.png");
  const quiet = await run("--url=" + base, "read-image", "--dest=" + other, "--url", route, "--quiet");
  assert.equal(quiet.code, 0);
  assert.equal(quiet.stdout, other + "\n");
  assert.deepEqual(requests, [get("/proxy" + url), get("/proxy/api/v1" + route)]);
});

test("active profile, UTF-8 path, legacy link without publication and supported image variants", async t => {
  const base = "/custom/api/v1";
  const { run, requests, directory, state } = await rig(t, { profile: { apiBasePath: base } });
  for (const [key, ext, media] of [
    ["jpg", "jpg", "jpeg"], ["progressive", "JPEG", "jpeg"], ["gif", "gif", "gif"],
    ["webp", "webp", "webp"], ["lossless", "webp", "webp"],
  ]) {
    const resource = "sources/资料库/assets/文档.assets/images/图 1." + ext;
    const dest = join(directory, key + "." + ext);
    state.reply = () => ({ body: samples[key], headers: { "Content-Type": "IMAGE/" + media + "; x=1" } });
    const data = envelope(await run("read-image", "--profile", "mock", "--url", resource, "--dest", dest, "--json"));
    assert.equal(data.media_type, "image/" + media);
    assert.equal(data.source_id, "资料库");
    assert.equal(data.bytes, samples[key].length);
    assert.deepEqual(await readFile(data.path), samples[key]);
    assert.deepEqual(requests.at(-1), get(base + "/" + encodeURI(resource)));
  }
  assert.equal(requests.length, 5);
});

test("foreign and malformed addresses cannot select a service or trigger a request", async t => {
  const { read, requests, directory, origin } = await rig(t);
  const foreign = await mockSag(t, () => png);
  for (const resource of [
    foreign.origin + url, "//" + foreign.origin.slice(7) + url, origin.replace("://", "://user:private-detail@") + url,
    url + "&access_token=private-detail", url + "&publication=other", url + "#tag", url + "%xx",
    route + "?publication=", route + "?publication=mock%2Dsag%2Donly",
    "/api/v1/system/capabilities", "/api/v1" + url, "file:///tmp/file.png",
    url.replace("/part/", "/../"), url.replace("/part/", "/%2e%2e/"), url.replace("/part/", "/%252e%252e/"),
    url.replace("/part/", "/p%2fr/"), url.replace("/part/", "/p%5cr/"), url.replace("/part/", "/p%00r/"),
    url.replace("/part/", "/p%252fr/"), url.replace(".assets/", ".cache/"), url.replace(".png", ".svg"),
  ]) envelope(await read(resource), 2, "INVALID_ARGUMENT");
  assert.deepEqual(requests, []);
  assert.deepEqual(foreign.requests, []);
  assert.deepEqual(await readdir(directory), []);
});

test("missing options and repeated resource flags are not interpreted as a connection", async t => {
  const { run, requests, origin, dest, directory } = await rig(t);
  for (const args of [
    ["read-image", "--url", url],
    ["read-image", "--dest", dest],
    ["--url", origin, "read-image", "--dest", dest],
    ["read-image", "--url", url, "--url", url, "--dest", dest],
    ["read-image", "--url=", "--dest", dest],
    ["read-image", "--url", url, "--dest", ""],
  ]) envelope(await run(...args, "--json"), 2, "INVALID_ARGUMENT");
  assert.deepEqual(requests, []);
  assert.deepEqual(await readdir(directory), []);
});

test("client-v1 is explicitly unsupported, with no fallback to a legacy connection", async t => {
  const profile = { apiBasePath: "/proxy/client/v1/api", authMode: "device" };
  const { read, requests, directory } = await rig(t, { profile });
  const error = envelope(await read(), 2, "INVALID_ARGUMENT");
  assert.match(error.message, /client-v1.*not expose image assets/i);
  assert.deepEqual(requests, []);
  assert.deepEqual(await readdir(directory), []);
});

test("reject both local and foreign redirects before contacting a second URL", async t => {
  const other = await mockSag(t, () => png);
  const { read, state, requests, directory } = await rig(t);
  for (const [status, location] of [[302, route], [307, other.origin + url]]) {
    state.reply = () => ({ status, headers: { Location: location }, body: "private-detail" });
    const error = envelope(await read(), 70, "INVALID_RESPONSE");
    assert.match(error.message, /redirect/i);
    assert.equal(error.status, status);
  }
  assert.deepEqual(requests, [get(url), get(url)]);
  assert.deepEqual(other.requests, []);
  assert.deepEqual(await readdir(directory), []);
});

for (const [status, exit, code] of [
  [403, 21, "PERMISSION_DENIED"], [410, 30, "RESOURCE_NOT_FOUND"], [503, 11, "SERVICE_NOT_READY"],
]) {
  test("HTTP " + status + " is sanitized, without retry or changing publication", async t => {
    const { read, state, directory, requests } = await rig(t);
    state.reply = () => ({ status, body: { detail: "private-detail", authorization: "Bearer mock-sag-only" } });
    const error = envelope(await read(), exit, code);
    assert.equal(error.status, status);
    assert.deepEqual(requests, [get(url)]);
    assert.deepEqual(await readdir(directory), []);
  });
}

test("reject HTML, forged MIME, mismatched extension, partial and encoded responses", async t => {
  const { read, state, directory } = await rig(t);
  const cases = [
    [{ body: samples.png, headers: { "Content-Type": "text/html" } }, 2, "UNSUPPORTED_FILE_TYPE"],
    [{ body: samples.jpg, headers: { "Content-Type": "image/jpeg" } }, 2, "UNSUPPORTED_FILE_TYPE"],
    [{ ...png, body: Buffer.from("<html>private-detail</html>") }, 70, "INVALID_RESPONSE"],
    [{ ...png, body: samples.jpg }, 70, "INVALID_RESPONSE"],
    [{ ...png, body: Buffer.alloc(0) }, 70, "INVALID_RESPONSE"],
    [{ ...png, status: 206 }, 70, "INVALID_RESPONSE"],
    [{ ...png, headers: { ...png.headers, "Content-Range": "bytes 0-3/20" } }, 70, "INVALID_RESPONSE"],
    [{ ...png, headers: { ...png.headers, "Content-Encoding": "gzip" } }, 70, "INVALID_RESPONSE"],
  ];
  for (const [reply, exit, code] of cases) {
    state.reply = () => reply;
    envelope(await read(), exit, code);
    assert.deepEqual(await readdir(directory), []);
  }
});

test("truncated containers for all four types and bad PNG CRC cannot become files", async t => {
  const { read, state, directory } = await rig(t);
  for (const ext of ["png", "jpg", "webp", "gif"]) {
    const headers = { "Content-Type": "image/" + (ext === "jpg" ? "jpeg" : ext) };
    state.reply = () => ({ headers, body: samples[ext].subarray(0, -1) });
    envelope(await read(url.replace(".png", "." + ext)), 70, "INVALID_RESPONSE");
  }
  const corrupt = Buffer.from(samples.png);
  corrupt[corrupt.length - 1] ^= 1;
  state.reply = () => ({ ...png, body: corrupt });
  envelope(await read(), 70, "INVALID_RESPONSE");
  assert.deepEqual(await readdir(directory), []);
});

test("length limits cover declared sizes and oversized chunked responses", async t => {
  const { read, state, directory, requests } = await rig(t);
  state.reply = () => ({ headers: { ...png.headers, "Content-Length": String(cap + 1) }, stall: true });
  envelope(await read(), 2, "FILE_TOO_LARGE");
  const block = Buffer.alloc(1024 * 1024);
  state.reply = () => ({ ...png, stream(res) {
    let left = cap + 1;
    function writeBlock() {
      while (left > 0 && !res.destroyed) {
        const part = block.subarray(0, Math.min(left, block.length));
        left -= part.length;
        if (!res.write(part)) return res.once("drain", writeBlock);
      }
      if (!res.destroyed) res.end();
    }
    writeBlock();
  } });
  envelope(await read(), 2, "FILE_TOO_LARGE");
  assert.deepEqual(requests, [get(url), get(url)]);
  assert.deepEqual(await readdir(directory), []);
});

test("profile timeout covers a stalled body and interrupted transfers leave no partial image", async t => {
  const profile = { timeouts: { connectionMs: 650, retrievalMs: 3000, uploadMs: 2000, jobWaitMs: 2000 } };
  const { read, state, directory, requests } = await rig(t, { profile });
  state.reply = () => ({ ...png, stall: true });
  envelope(await read(), 10, "REQUEST_TIMEOUT");
  state.reply = () => ({ ...png, stream(res) {
    res.write(samples.png.subarray(0, 12));
    setTimeout(() => res.destroy(), 20);
  } });
  envelope(await read(), 10, "NETWORK_UNREACHABLE");
  assert.deepEqual(requests, [get(url), get(url)]);
  assert.deepEqual(await readdir(directory), []);
});

test("existing files and absent parent directories fail without a GET", async t => {
  const { read, dest, directory, requests } = await rig(t);
  await writeFile(dest, "existing");
  envelope(await read(), 2, "FILE_CHANGED");
  envelope(await read(url, join(directory, "missing", "a.png")), 2, "FILE_NOT_FOUND");
  assert.equal(await readFile(dest, "utf8"), "existing");
  assert.deepEqual(requests, []);
  assert.deepEqual(await readdir(directory), ["测试 结果.png"]);
});

test("a new file appearing during the GET is not overwritten or removed", async t => {
  const { read, dest, state, directory, requests } = await rig(t);
  state.reply = () => {
    writeFileSync(dest, "concurrent writer", { flag: "wx" });
    return png;
  };
  envelope(await read(), 2, "FILE_CHANGED");
  assert.equal(await readFile(dest, "utf8"), "concurrent writer");
  assert.deepEqual(requests, [get(url)]);
  assert.deepEqual(await readdir(directory), ["测试 结果.png"]);
});

test("a disk write failure after the first bytes removes the file created by this request", async t => {
  // Only this isolated CLI process simulates a full disk, using the real
  // exclusive open, short write, file identity, close and cleanup paths.
  const simulateFullDisk = `
    import fs from "node:fs/promises";
    import { syncBuiltinESMExports } from "node:module";
    const open = fs.open;
    fs.open = async (path, flags, mode) => {
      const file = await open(path, flags, mode);
      if (flags === "wx" && path.endsWith(".png")) {
        file.writeFile = async data => {
          await file.write(data.subarray(0, 8));
          throw Object.assign(new Error("private-detail"), { code: "ENOSPC" });
        };
      }
      return file;
    };
    syncBuiltinESMExports();
  `;
  const nodeArgs = ["--import", "data:text/javascript," + encodeURIComponent(simulateFullDisk)];
  const { read, requests, directory } = await rig(t, { nodeArgs });
  envelope(await read(), 70, "INTERNAL_ERROR");
  assert.deepEqual(requests, [get(url)]);
  assert.deepEqual(await readdir(directory), []);
});

test("a search term named read-image still accepts the global service URL after the command", async t => {
  const { run, state, origin, requests } = await rig(t);
  state.reply = () => ({ body: {
    query: "read-image", sections: [], images: [], events: [], entities: [], relations: [],
    source_hits: [], exploration_id: null, summary: "", stats: {},
  } });
  const result = envelope(await run("search", "read-image", "--url", origin + "/test/api/v1", "--json"));
  assert.equal(result.query, "read-image");
  assert.deepEqual(requests.map(r => r.path), ["/test/api/v1/search"]);
});
