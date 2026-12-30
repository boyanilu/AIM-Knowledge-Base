import assert from "node:assert/strict";
import { mkdir, mkdtemp, rm, symlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

const { outputFiles } = await build({
  entryPoints: [fileURLToPath(new URL("../src/products/sag-personal/profile/discovery.ts", import.meta.url))],
  bundle: true, write: false, platform: "node", format: "esm", target: "node20.19",
});
const { discoverLocalOrigin: discover } = await import("data:text/javascript;base64," +
  Buffer.from(outputFiles[0].contents).toString("base64"));

async function fixture(t) {
  const home = await mkdtemp(join(tmpdir(), "sag-discovery-private-"));
  t.after(() => rm(home, { recursive: true, force: true }));
  const env = { HOME: home, USERPROFILE: home, APPDATA: join(home, "Roaming"), XDG_CONFIG_HOME: join(home, "xdg") };
  const file = process.platform === "win32" ? join(env.APPDATA, "AIM-KB", "connection.json")
    : process.platform === "darwin" ? join(home, "Library", "Application Support", "SAG", "dsh-connection.json")
    : join(env.XDG_CONFIG_HOME, "sag", "dsh-connection.json");
  return { env, file, custom: join(home, "private-export.json") };
}

async function publish(file, apiUrl, instanceId) {
  await mkdir(dirname(file), { recursive: true });
  await writeFile(file, JSON.stringify({ schemaVersion: 1, apiUrl, instanceId, accessToken: "private-connector" }));
}

async function conflict(env) {
  await assert.rejects(discover(env), error => {
    assert.equal(error.code, "CONFIG_CONFLICT");
    assert.equal(error.exitCode, 50);
    assert.equal(error.cause, undefined);
    assert.doesNotMatch(JSON.stringify(error.toShape()), /private|sag-discovery|outside\.example/iu);
    return true;
  });
}

test("edition discovery needs the selected file, matching address and unauthenticated health", async t => {
  const { env } = await fixture(t);
  let origin = "http://127.0.0.1:8123";
  const profile = join(env.HOME, "a", "profile.json");
  const file = join(env.HOME, "data", "a", "connection.json");
  await mkdir(dirname(profile));
  await writeFile(profile, JSON.stringify({ id: "a", web: "A", agent: "AI", slogan: "Test", features: [] }));
  Object.assign(env, {
    AIM_EDITION_ID: "a", SAG_DESKTOP_PORT: "8123", SAG_DESKTOP_API_PORT: "8123",
    SAG_EDITION_FILE: profile, SAG_CLIENT_PUBLIC_URL: origin,
    SAG_CLI_CONFIG: join(dirname(file), "aimkb", "config.yaml"),
    SAG_DSH_PUBLIC_URL: origin, SAG_DSH_CONNECTION_FILE: file,
  });
  let edition = "a";
  let instanceId = "a".repeat(32);
  const request = t.mock.method(globalThis, "fetch", async (url, init) => {
    assert.equal(url, origin + "/api/v1/system/health");
    assert.equal(init.headers, undefined);
    assert.equal(init.redirect, "error");
    return Response.json({ status: "ok", edition, features: [], instanceId });
  });
  await conflict(env);
  await publish(file, "http://127.0.0.1:8124/api/v1", instanceId);
  await conflict(env);
  assert.equal(request.mock.callCount(), 0);
  await publish(file, origin + "/api/v1");
  await conflict(env);
  await publish(file, origin + "/api/v1", "bad");
  await conflict(env);
  await publish(file, origin + "/api/v1", instanceId);
  const stale = join(env.HOME, "data", "b", "connection.json");
  const journal = join(dirname(stale), "aimkb", "config.yaml");
  await publish(stale, origin + "/api/v1", instanceId);
  await conflict({ ...env, SAG_CLI_CONFIG: journal });
  await conflict({ ...env, SAG_DSH_CONNECTION_FILE: stale, SAG_CLI_CONFIG: journal });
  await conflict({ ...env, SAG_CLIENT_PUBLIC_URL: "http://127.0.0.1:8124" });
  await conflict({ ...env, SAG_EDITION_FILE: undefined });
  await conflict({ ...env, AIM_EDITION_ID: "b" });
  assert.equal(request.mock.callCount(), 0);
  assert.equal(await discover(env), origin);
  instanceId = undefined;
  await conflict(env);
  instanceId = "b".repeat(32);
  await conflict(env);
  await publish(file, origin + "/api/v1", instanceId);
  assert.equal(await discover(env), origin);
  edition = "b";
  await conflict(env);
  edition = undefined;
  await conflict(env);
  edition = "a";
  origin = "http://127.0.0.1";
  Object.assign(env, {
    SAG_DESKTOP_PORT: "80", SAG_DESKTOP_API_PORT: "80",
    SAG_CLIENT_PUBLIC_URL: origin, SAG_DSH_PUBLIC_URL: origin + ":80",
  });
  await publish(file, origin + "/api/v1", instanceId);
  assert.equal(await discover(env), origin);
  await publish(file, origin + ":80/api/v1", instanceId);
  assert.equal(await discover({ ...env, SAG_CLIENT_PUBLIC_URL: origin + ":80", SAG_DSH_PUBLIC_URL: origin }), origin);
  await conflict({ ...env, SAG_DESKTOP_PORT: "81" });
  await conflict({ ...env, SAG_DESKTOP_PORT: "080", SAG_DESKTOP_API_PORT: "080" });
  await conflict({ ...env, SAG_CLIENT_PUBLIC_URL: origin + ":8080" });
});

test("discovery prefers the actual desktop port, then configured port, public URL and exported API", async t => {
  const { env, file, custom } = await fixture(t);
  assert.equal(await discover(env), "http://127.0.0.1:8000");
  await publish(file, "http://127.0.0.1:50412/api/v1");
  assert.equal(await discover(env), "http://127.0.0.1:50412");
  env.SAG_DSH_CONNECTION_FILE = custom;
  await conflict(env); // Missing explicit export must not silently pick the other installation.
  await publish(custom, "https://[::1]:49013/api/v1/");
  assert.equal(await discover(env), "https://[::1]:49013");
  env.SAG_DSH_PUBLIC_URL = "http://localhost:8123/";
  assert.equal(await discover(env), "http://localhost:8123");
  env.SAG_DESKTOP_API_PORT = "8001";
  assert.equal(await discover(env), "http://127.0.0.1:8001");
  env.SAG_DESKTOP_PORT = "59999";
  assert.equal(await discover(env), "http://127.0.0.1:59999");
});

test("Windows uses the shared file under the user profile when APPDATA is missing", {
  skip: process.platform !== "win32",
}, async t => {
  const { env } = await fixture(t);
  delete env.APPDATA;
  const roaming = join(env.USERPROFILE, "AppData", "Roaming");
  await publish(join(roaming, "SAG", "dsh-connection.json"), "http://localhost:8123/api/v1");
  assert.equal(await discover(env), "http://127.0.0.1:8000");
  await publish(join(roaming, "AIM-KB", "connection.json"), "http://localhost:9123/api/v1");
  assert.equal(await discover(env), "http://localhost:9123");
});

test("bad runtime hints do not fall through to an otherwise valid export", async t => {
  const { env, file } = await fixture(t);
  await publish(file, "http://127.0.0.1:50100/api/v1");
  for (const port of ["", "0", "-1", "1234/api/v1", "65536", "8000\n", "private"]) {
    await conflict({ ...env, SAG_DESKTOP_PORT: port, SAG_DESKTOP_API_PORT: "8001" });
    await conflict({ ...env, SAG_DESKTOP_API_PORT: port });
  }
  for (const url of ["", "https://outside.example", "http://localhost:8000/../", "http://localhost:8000?private"])
    await conflict({ ...env, SAG_DSH_PUBLIC_URL: url });
});

test("discovery uses the loopback API path independently of export version metadata", async t => {
  const { env, file, custom } = await fixture(t);
  await mkdir(dirname(file), { recursive: true });
  for (const schemaVersion of [2, undefined]) {
    await writeFile(file, JSON.stringify({ schemaVersion, apiUrl: "http://localhost:9123/api/v1" }));
    assert.equal(await discover(env), "http://localhost:9123");
  }
  for (const apiUrl of [
    "https://outside.example/api/v1", "http://localhost.outside.example/api/v1",
    "http://private@localhost/api/v1", "http://127.1/api/v1", "http://127.0.0.999/api/v1",
    "http://127.0.0.1:0/api/v1", "http://localhost/x/../api/v1", "http://localhost/%2e%2e/api/v1",
    "http://localhost//api/v1", "http://localhost/api/v1?", "http://localhost/api/v1#private",
    "file:///api/v1", "http://localhost", "http://localhost/other", undefined, null, {},
  ]) {
    await publish(file, apiUrl);
    await conflict(env);
  }
  for (const raw of ["", '{"private":', '{"schemaVersion":2}',
    '{"schemaVersion":1,"apiUrl":"http://localhost/api/v1"}' + " ".repeat(64 * 1024)]) {
    await writeFile(file, raw);
    await conflict(env);
  }
  for (const path of ["", "private.json", "//outside.example/private.json", custom + ".txt"])
    await conflict({ ...env, SAG_DSH_CONNECTION_FILE: path });
  await mkdir(custom);
  await conflict({ ...env, SAG_DSH_CONNECTION_FILE: custom });
  if (process.platform !== "win32") {
    await publish(file, "http://127.0.0.1:1234/api/v1");
    const link = join(custom, "link.json");
    await symlink(file, link);
    await conflict({ ...env, SAG_DSH_CONNECTION_FILE: link });
  }
});
