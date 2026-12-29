import assert from "node:assert/strict";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { info, session } from "./support/device.mjs";
import { mockSag } from "./support/mock-sag.mjs";

const api = "/api/v1";
const client = "/client/v1";

async function fixture(t, mode = "local") {
  const dir = await mkdtemp(join(tmpdir(), "aimkb-editions-"));
  t.after(() => rm(dir, { recursive: true, force: true, maxRetries: 3 }));
  const state = { edition: "b", features: [], status: 200 };
  let starts = 0;
  const user = { id: "one", name: "Alice", email: "", created_at: "2026-01-01T00:00:00Z" };
  const { run, requests, origin, env } = await mockSag(t, ({ path, method, body }, signed) => {
    if (!signed) {
      if (path === api + "/system/health") return { body: {
        status: "ok", edition: state.edition, features: state.features, instanceId: state.instanceId,
      } };
      if (path === "/") return { body: { name: "SAG" } };
      if (path === api + "/auth/status") return { body: { mode } };
      if (mode === "local" && path === api + "/auth/login") return { body: { user, access_token: "mock-sag-only" } };
      if (mode === "password") {
        if (path === client + "/info") return { body: { ...info, api_base_path: client + "/api" } };
        if (path === client + "/device/code") return { body: { device_code: "test", user_code: "TEST",
          verification_uri: origin + "/approve", expires_in: 120, interval: 0 } };
        if (path === client + "/token" && body.device_code === "test")
          return { body: { exchange_ticket: "ticket", expires_in: 120 } };
        if (path === client + "/token" && body.exchange_ticket === "ticket")
          return { body: { ...session, token_type: "Bearer", access_token: "mock-sag-only", refresh_token: "mock-refresh" } };
      }
      return { status: 401 };
    }
    if (path === api + "/auth/me") return { body: user };
    if (method === "GET" && path === (mode === "local" ? api : client + "/api") + "/sources")
      return { status: state.status, body: [] };
    if (path === api + "/sources" || path === api + "/sources/trial") return {
      status: method === "POST" ? 201 : 200, body: {
        id: "trial", name: "Sample", source_type: "document", connector_kind: "file_upload", status: "active",
        description: "", document_count: 0, chunk_count: 0, event_count: 0, created_at: user.created_at, updated_at: user.created_at,
      },
    };
    return { status: 404 };
  }, {
    nodeArgs: ["--import", new URL("./support/file-keyring.mjs", import.meta.url).href], files: ["keys.json"],
    childTimeoutMs: 60_000, // Device authorization locks several private files with verified Windows ACLs.
  });
  delete env.SAG_TOKEN;
  delete env.SAG_URL;
  async function select(id, root = "current") {
    const profile = join(dir, id);
    const library = join(dir, root, id);
    await mkdir(profile, { recursive: true });
    await mkdir(library, { recursive: true });
    state.edition = id;
    state.instanceId = (++starts).toString(16).padStart(32, "0");
    state.features = [];
    Object.assign(env, {
      AIM_EDITION_ID: id, SAG_EDITION_FILE: join(profile, "profile.json"),
      SAG_DSH_PUBLIC_URL: origin, SAG_CLIENT_PUBLIC_URL: origin, SAG_CLIENT_WEB_URL: origin,
      SAG_DSH_CONNECTION_FILE: join(library, "connection.json"), SAG_CLI_CONFIG: join(library, "aimkb", "config.yaml"),
      SAG_DESKTOP_PORT: new URL(origin).port, SAG_DESKTOP_API_PORT: new URL(origin).port,
    });
    await writeFile(env.SAG_EDITION_FILE, JSON.stringify({ id, web: "Test " + id, agent: "AI",
      slogan: "Example", features: state.features }));
    await writeFile(env.SAG_DSH_CONNECTION_FILE, JSON.stringify({
      apiUrl: origin + api, instanceId: state.instanceId, accessToken: "sag_local_unused",
    }));
  }
  async function json(args, code) {
    requests.length = 0;
    const result = await run("--json", ...args);
    assert.doesNotMatch(result.stdout + result.stderr, /mock-sag-only|mock-refresh|sag_local_unused/u);
    const response = JSON.parse(result.stdout);
    assert.equal(response.error?.code, code, result.stdout);
    assert.equal(response.ok, !code);
    assert.equal(Boolean(result.code), Boolean(code));
    if (code === "AUTH_REQUIRED") {
      assert.match([response.error.message, response.error.hint].join(" "), /--data-home/u);
    }
    return response.data;
  }
  return { json, select, run, requests, state, env };
}

test("edition login belongs to its library even on a reused port", async t => {
  const { json, select, run, requests, state, env } = await fixture(t);
  const login = ["auth", "login", "--name", "Alice"];
  const list = ["source", "list"];
  for (const id of ["default", "a"]) {
    await select(id);
    assert.ok((await run("--help")).stdout.includes("Test " + id));
    await json(["profile", "list"], "INVALID_ARGUMENT");
    assert.deepEqual(requests, []);
  }
  await json(login);
  await select("b");
  assert.match((await run("--help")).stdout, /Test b/u);
  assert.doesNotMatch((await run("auth", "login", "--help")).stdout, /--web-url/u);
  const identity = await json(["auth", "status"]);
  assert.deepEqual([identity.edition, identity.product, identity.authenticated], ["b", "Test b", false]);
  assert.match(identity.hint, /edition b.*--api-port.*--web-port.*--data-home.*auth login --name/u);
  const doctor = await json(["doctor"]);
  assert.equal(doctor.checks.find(check => check.name === "authentication").hint, identity.hint);
  await json(["auth", "login"], "AUTH_REQUIRED");
  await json(list, "AUTH_REQUIRED");
  await json(login);
  const receipt = await json(["source", "create", "Sample"]);
  assert.match(receipt.checks[0], /edition b.*--api-port.*--web-port.*--data-home.*operation get/u);
  assert.ok(!receipt.checks[0].includes(env.SAG_DSH_CONNECTION_FILE));
  const capabilities = await json(["capabilities"]);
  assert.deepEqual([capabilities.edition, capabilities.product, capabilities.features], ["b", "Test b", []]);
  state.status = 401;
  await json(list, "AUTH_REQUIRED");
  assert.deepEqual(requests.filter(r => r.path.endsWith("/sources")).map(r => r.path), [api + "/sources"]);
  state.status = 200;
  await json(["--url", env.SAG_CLIENT_PUBLIC_URL, ...list], "CONFIG_CONFLICT");
  assert.deepEqual(requests, []);
  state.features = ["unexpected"];
  await json(list, "CONFIG_CONFLICT");
  assert.deepEqual(requests.map(r => r.path), [api + "/system/health"]);
  await select("b", "sandbox");
  await json(list, "AUTH_REQUIRED");
  const prior = env.SAG_DSH_CONNECTION_FILE;
  const priorConfig = env.SAG_CLI_CONFIG;
  await select("b");
  const current = env.SAG_DSH_CONNECTION_FILE;
  const currentConfig = env.SAG_CLI_CONFIG;
  env.SAG_DSH_CONNECTION_FILE = prior;
  env.SAG_CLI_CONFIG = priorConfig;
  await json(login, "CONFIG_CONFLICT");
  assert.deepEqual(requests.map(r => r.path), [api + "/system/health"]);
  env.SAG_DSH_CONNECTION_FILE = current;
  env.SAG_CLI_CONFIG = currentConfig;
  assert.equal((await json(["auth", "status"])).authenticated, true);
  await json(["auth", "logout"]);
  await select("a");
  assert.deepEqual(await json(["source", "list"]), []);
});

test("a password edition uses its own approval page and only the client-v1 source route", async t => {
  const { select, json, requests, env } = await fixture(t, "password");
  await select("b");
  const identity = await json(["auth", "status"]);
  assert.match(identity.hint, /edition b.*--data-home.*auth login and approve/u);
  env.SAG_CLIENT_WEB_URL = "http://127.0.0.1:1";
  await json(["auth", "login", "--no-browser"], "CONFIG_CONFLICT");
  assert.equal(requests.some(r => r.path === client + "/token"), false);
  env.SAG_CLIENT_WEB_URL = env.SAG_CLIENT_PUBLIC_URL;
  await json(["auth", "login", "--no-browser"]);
  assert.deepEqual(await json(["source", "list"]), []);
  assert.deepEqual(requests.filter(r => r.path.endsWith("/sources")).map(r => r.path), [client + "/api/sources"]);
});
