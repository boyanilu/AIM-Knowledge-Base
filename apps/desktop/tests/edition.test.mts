import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, symlinkSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import path from "node:path";
import test, { type TestContext } from "node:test";
import { fileURLToPath } from "node:url";
import { runInNewContext } from "node:vm";

import { createEditionDirectory, desktopEdition, developmentRoot, runtimeEnvironment, verifyEdition } from "../src/edition.ts";
import { editionProfileEnvironment, editionStorage } from "../src/runtime-policy.ts";
import { WorkspaceProfiles } from "../src/workspace-profiles.ts";

const desktop = fileURLToPath(new URL("../", import.meta.url));
const root = path.resolve(desktop, "../..");
const profile = (id: string) => path.join(root, "editions", id, "profile.json");
const env = (id: string) => ({ AIM_EDITION_ID: id, SAG_EDITION_FILE: profile(id) });
function fixture(t: TestContext) {
  const dir = realpathSync(mkdtempSync(path.join(tmpdir(), "aim-edition-")));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  return dir;
}

function builder(id?: string, more = {}) {
  const selection = id ? env(id) : {};
  return spawnSync(process.execPath, ["-e", "console.log(JSON.stringify(require('./electron-builder.config.cjs')))"], {
    cwd: desktop, encoding: "utf8", env: { ...runtimeEnvironment(desktopEdition(false, "", undefined, selection)), ...selection, ...more },
  });
}

test("local pages use drive and UNC icons, with the packaged default when absent", () => {
  const script = readFileSync(path.join(desktop, "assets", "brand.js"), "utf8");
  const source = (image: string, localOnly = true) => {
    const icon = { src: "" };
    runInNewContext(script, {
      URL, URLSearchParams, location: { search: new URLSearchParams({ icon: image, localOnly: localOnly ? "1" : "0" }).toString() },
      document: { body: { classList: { toggle() {} } }, getElementById: () => icon },
    });
    return icon.src;
  };
  for (const image of ["file:///C:/AIM%20app/icon.png", "file://server/share/AIM%20app/icon.png"]) {
    assert.equal(source(image), image);
  }
  assert.equal(source(""), "./wordmark.png");
  assert.equal(source("https://example.invalid/icon.png"), "./wordmark.png");
  assert.equal(source("", false), "./aim.png");
});

test("the public desktop uses the default brand without changing the original installation", () => {
  const result = builder(undefined, { SAG_UPDATE_GITHUB_REPOSITORY: "boyanilu/AIM-Knowledge-Base" });
  assert.equal(result.status, 0, result.stderr);
  const config = JSON.parse(result.stdout);
  const { web } = JSON.parse(readFileSync(profile("default"), "utf8"));
  assert.equal(config.extraMetadata.description, web);
  assert.equal(config.nsis.shortcutName, web);
  assert.equal(config.win.icon, "assets/aim.png");
  assert.equal(config.extraMetadata.aimEdition, undefined);
  assert.ok(!config.files.some((file: string) => /wordmark|shanghuo|beihang/i.test(file)));
  assert.ok(!config.extraResources.some((item: { to: string }) => item.to.startsWith("editions/")));
  assert.equal(config.publish.url, "https://github.com/boyanilu/AIM-Knowledge-Base/releases/download/desktop-manual-updates");
  if (process.platform === "win32") {
    assert.equal(config.productName, web);
    assert.equal(config.appId, "io.github.boyanilu.aimkb");
    assert.equal(config.win.executableName, "AIM Knowledge Base");
    assert.equal(config.extraMetadata.productName, "AIM Knowledge Base");
    assert.equal(config.extraMetadata.name, "aim-knowledge-base-desktop");
  }
});

test("customer builds have different installer identities and contain only their own selected profile", () => {
  const a = JSON.parse(builder("a").stdout);
  const b = JSON.parse(builder("b").stdout);
  const generic = JSON.parse(builder("default").stdout);
  for (const field of ["appId", "productName"]) assert.notEqual(a[field], b[field]);
  for (const [id, config] of [["a", a], ["b", b], ["default", generic]] as const) {
    const { web } = JSON.parse(readFileSync(profile(id), "utf8"));
    assert.equal(config.extraMetadata.description, web);
    assert.equal(config.nsis.shortcutName, `${web} (${id})`);
    assert.equal(config.win.icon, "assets/aim.png");
    assert.equal(config.mac.icon, config.win.icon);
    assert.ok(config.files.includes(config.win.icon));
    const hasBrand = existsSync(path.join(path.dirname(profile(id)), "icon.png"));
    assert.equal(config.files.includes("assets/wordmark.png"), !hasBrand);
    assert.equal(config.files.includes("assets/wordmark-background.svg"), !hasBrand);
  }
  assert.notEqual(a.win.artifactName, b.win.artifactName);
  assert.notEqual(a.directories.output, b.directories.output);
  assert.equal(b.publish, null);
  assert.equal(b.extraMetadata.aimEdition.id, "b");
  assert.equal(b.extraResources.filter((item: { to: string }) => item.to.startsWith("editions/")).length, 1);
  assert.ok(b.extraResources.some((item: { to: string }) => item.to === "editions/b"));
  for (const more of [{ SAG_UPDATE_GITHUB_REPOSITORY: "a/b" }, { SAG_DESKTOP_APP_ID: a.appId }, { SAG_EDITION_FILE: profile("a") }]) {
    assert.notEqual(builder("b", more).status, 0);
  }
});

test("installed identity ignores shell overrides and rejects missing or substituted resources", t => {
  const resources = fixture(t);
  const folder = path.join(resources, "editions", "b");
  mkdirSync(folder, { recursive: true });
  const stamp = JSON.parse(builder("b").stdout).extraMetadata.aimEdition;
  assert.equal(desktopEdition(true, resources, undefined, env("a")), undefined);
  assert.throws(() => desktopEdition(true, resources, stamp), { code: "ENOENT" });
  const copy = (id: string) => writeFileSync(path.join(folder, "profile.json"), JSON.stringify(JSON.parse(readFileSync(profile(id), "utf8"))));
  copy("b");
  const icon = path.join(folder, "icon.png");
  writeFileSync(icon, readFileSync(path.join(path.dirname(profile("b")), "icon.png")));
  const selected = desktopEdition(true, resources, stamp, env("a"))!;
  assert.equal(selected.id, "b");
  assert.equal(selected.icon, icon);
  copy("a");
  assert.throws(() => desktopEdition(true, resources, stamp), /资源不匹配/);
  copy("b");
  writeFileSync(icon, "replaced");
  assert.throws(() => desktopEdition(true, resources, stamp), /资源不匹配/);
});

test("installation data and tool discovery stay under the edition even beside a legacy library", t => {
  const dir = fixture(t);
  const resources = path.join(dir, "app", "resources");
  const user = path.join(dir, "user");
  mkdirSync(path.join(user, ".data"), { recursive: true });
  const legacy = path.join(user, ".data", "sag.db");
  writeFileSync(legacy, "preserve");
  const a = desktopEdition(false, "", undefined, env("a"))!;
  const b = desktopEdition(false, "", undefined, env("b"))!;
  const storage = editionStorage(user, b, resources);
  const data = path.join(dir, "data", "b");
  assert.equal(storage.data, data);
  assert.equal(storage.cwd, data);
  assert.equal(editionStorage(user, b).data, path.join(user, "data", "b"));
  const settings = editionProfileEnvironment(user, storage, b, "http://127.0.0.1:8200", "http://localhost:4987");
  assert.equal(settings.SAG_DATABASE_URL, "sqlite+aiosqlite:///./sag.db");
  assert.equal(settings.SAG_DATA_DIR, path.join(data, "engine"));
  assert.equal(settings.SAG_UPLOAD_DIR, path.join(data, "uploads"));
  assert.equal(settings.SAG_DSH_CONNECTION_FILE, path.join(data, "connection.json"));
  assert.equal(settings.SAG_DSH_LOCAL_DISCOVERY, "false");
  assert.throws(() => editionProfileEnvironment(user, storage, a, "", ""), /共用/);
  assert.equal(readFileSync(legacy, "utf8"), "preserve");
  assert.deepEqual(runtimeEnvironment(b, {
    ...env("a"), sag_database_url: "foreign", NEXT_PUBLIC_API_BASE: "other", OPENAI_API_KEY: "foreign", LANG: "C",
  }), { LANG: "C" });
  symlinkSync(user, path.join(dir, "data"), process.platform === "win32" ? "junction" : "dir");
  assert.throws(() => createEditionDirectory(storage.data), /重定向/);
  assert.equal(existsSync(path.join(user, "b")), false);
});

test("development requires the matching owner, loopback API and Web, and a local workspace", t => {
  const dir = fixture(t);
  const b = desktopEdition(false, "", undefined, env("b"))!;
  const data = path.join(dir, "b");
  mkdirSync(data);
  const settings = { SAG_DATA_DIR: path.join(data, "engine"), SAG_DSH_CONNECTION_FILE: path.join(data, "connection.json"),
    SAG_CLIENT_WEB_URL: "http://localhost:4100",
    SAG_DESKTOP_DEV_WEB_URL: "http://localhost:4100", SAG_DESKTOP_API_PORT: "9100", SAG_CLIENT_PUBLIC_URL: "http://127.0.0.1:9100" };
  writeFileSync(path.join(data, ".edition"), "a");
  assert.throws(() => developmentRoot(b, settings), /不匹配/);
  writeFileSync(path.join(data, ".edition"), "b");
  assert.equal(developmentRoot(b, settings), data);
  assert.throws(() => developmentRoot(b, { ...settings, SAG_DSH_CONNECTION_FILE: path.join(dir, "connection.json") }));
  assert.throws(() => developmentRoot(b, { ...settings, SAG_DESKTOP_DEV_WEB_URL: "https://other.invalid" }));
  const saved = new WorkspaceProfiles(dir);
  const remote = saved.save({ name: "Remote", webUrl: "https://other.invalid", deployment: "standard" });
  saved.activate(remote.id);
  const local = new WorkspaceProfiles(dir, true);
  assert.equal(local.read().activeId, "local");
  assert.throws(() => local.activate(remote.id));
  assert.throws(() => local.save({ name: "Remote", webUrl: "https://other.invalid", deployment: "standard" }));
  assert.equal(saved.read().activeId, remote.id);
});

test("a file occupying the edition directory or an ancestor is identified and preserved", t => {
  const occupied = path.join(fixture(t), "data");
  writeFileSync(occupied, "preserve");
  for (const target of [occupied, path.join(occupied, "b", "engine")]) {
    assert.throws(() => createEditionDirectory(target), (error: Error) =>
      error.message.includes("被文件占用") && error.message.includes(occupied));
  }
  assert.equal(readFileSync(occupied, "utf8"), "preserve");
});

test("edition probes retry a dropped connection, but not a bad response or a cancellation", async t => {
  const edition = desktopEdition(false, "", undefined, env("b"))!;
  const file = path.join(fixture(t), "connection.json");
  const url = "http://127.0.0.1:8000";
  writeFileSync(file, JSON.stringify({ apiUrl: url + "/api/v1", instanceId: "selected" }));
  const abort = new AbortController();
  const check = () => verifyEdition(url, edition, file, abort.signal);
  const unavailable = new Response("unavailable", { status: 503 });
  const health = { status: "ok", edition: "b", features: ["pcd"], instanceId: "selected" };
  const replies = [Response.json(health), unavailable, new Response("<html>"), Response.json({ ...health, edition: "a" })];
  let attempts = 0;
  t.mock.method(globalThis, "fetch", async () => {
    if (++attempts === 1) throw new TypeError("connection reset");
    if (replies.length) return replies.shift()!;
    abort.abort(new Error("cancelled"));
    throw abort.signal.reason;
  });
  await check();
  assert.equal(attempts, 2);
  await assert.rejects(check(), /HTTP 503/);
  assert.equal(unavailable.bodyUsed, true);
  await assert.rejects(check(), /响应格式异常/);
  await assert.rejects(check(), /版本或功能.*不匹配/);
  await assert.rejects(check(), /cancelled/);
  assert.equal(attempts, 6);
});

test("a persistently unreachable edition fails with a bounded, localized diagnostic", async t => {
  const edition = desktopEdition(false, "", undefined, env("b"))!;
  const probe = t.mock.method(globalThis, "fetch", async () => { throw new TypeError("fetch failed"); });
  await assert.rejects(verifyEdition("http://127.0.0.1:8000", edition, undefined, new AbortController().signal),
    /无法连接本机服务核验版本/);
  assert.equal(probe.mock.callCount(), 3);
});

test("desktop verifies edition and features before opening a local session", async t => {
  const edition = desktopEdition(false, "", undefined, env("b"))!;
  const response = { status: "ok", edition: "b", features: ["pcd"], instanceId: "selected" };
  const server = createServer((req, res) => {
    assert.equal(req.url, "/api/v1/system/health");
    assert.equal(req.headers.authorization, undefined);
    res.end(JSON.stringify(response));
  });
  await new Promise<void>(resolve => server.listen(0, "127.0.0.1", resolve));
  t.after(() => { server.close(); });
  const address = server.address();
  assert.ok(address && typeof address !== "string");
  const url = "http://127.0.0.1:" + address.port;
  const file = path.join(fixture(t), "connection.json");
  const check = () => verifyEdition(url, edition, file, new AbortController().signal);
  writeFileSync(file, JSON.stringify({ apiUrl: url + "/api/v1", instanceId: "selected" }));
  await check();
  response.instanceId = "another";
  await assert.rejects(check(), /实例不匹配/);
  response.instanceId = "selected";
  response.edition = "a";
  await assert.rejects(check(), /不匹配/);
  response.edition = "b";
  response.features = [];
  await assert.rejects(check(), /不匹配/);
});
