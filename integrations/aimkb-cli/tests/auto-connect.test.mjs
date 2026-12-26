import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdir, mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { basename, dirname, join, resolve } from "node:path";
import test from "node:test";
import { promisify } from "node:util";
import { cli } from "./support/entry.mjs";

const exec = promisify(execFile);
const moduleUrl = code => "data:text/javascript," + encodeURIComponent(code);

// No listener or live fetch. Reject any other endpoint, credential or route.
async function fakeFetch(url, init = {}) {
  const { MOCK_ORIGIN, MOCK_USER, MOCK_OFFLINE } = process.env;
  const { origin, pathname } = new URL(url);
  if (origin !== MOCK_ORIGIN) process.exit(92);
  const request = (init.method ?? "GET") + " " + pathname;
  fs.appendFileSync("requests.txt", request + "\n");
  const user = { id: MOCK_USER, name: MOCK_USER, email: "", created_at: "2026-01-01T00:00:00Z" };
  const token = "fake-personal-" + new URL(url).port + "-" + user.id;
  const anonymous = ["GET /", "GET /api/v1/auth/status", "POST /api/v1/auth/login"].includes(request);
  if (new Headers(init.headers).get("authorization") !== (anonymous ? null : "Bearer " + token)) process.exit(93);
  if (MOCK_OFFLINE) throw new TypeError("simulated connection failure");
  if (request === "GET /") return Response.json({ name: "SAG" });
  if (request === "GET /api/v1/auth/status") return Response.json({ mode: "local" });
  if (request === "POST /api/v1/auth/login") {
    if (JSON.parse(init.body).name !== user.name) process.exit(94);
    return Response.json({ access_token: token, user });
  }
  if (request === "GET /api/v1/auth/me") {
    if (process.env.MOCK_EXPIRED)
      return Response.json({ error: { code: "expired_token" } }, { status: 401 });
    return Response.json(user);
  }
  if (request === "GET /api/v1/sources") return Response.json([]);
  const source = {
    id: "auto_source", name: "示例资料", description: "", source_type: "document",
    connector_kind: "file_upload", status: "active", document_count: 0, chunk_count: 0, event_count: 0,
    created_at: user.created_at, updated_at: user.created_at,
  };
  if (request === "POST /api/v1/sources") return Response.json(source, { status: 201 });
  if (request === "GET /api/v1/sources/auto_source") return Response.json(source);
  process.exit(95);
}

const keyring = new URL("./support/file-keyring.mjs", import.meta.url).href;
const preload = moduleUrl("import {syncBuiltinESMExports} from 'node:module';" +
  "import fs from 'node:fs';import os from 'node:os';import net from 'node:net';" +
  "os.homedir=()=>process.cwd();" +
  "net.Socket.prototype.connect=()=>process.exit(96);syncBuiltinESMExports();" +
  "globalThis.fetch=" + fakeFetch.toString() + ";");

async function fixture(t) {
  const parent = resolve(tmpdir());
  const home = await mkdtemp(join(parent, "sag-auto-connect-"));
  t.after(async () => {
    assert.equal(dirname(resolve(home)), parent);
    assert.ok(basename(home).startsWith("sag-auto-connect-"));
    await rm(home, { recursive: true, force: true, maxRetries: 3 });
  });
  const file = process.platform === "win32" ? join(home, "AIM-KB", "connection.json")
    : process.platform === "darwin" ? join(home, "Library", "Application Support", "SAG", "dsh-connection.json")
    : join(home, "sag", "dsh-connection.json");
  await mkdir(dirname(file), { recursive: true });
  const env = {
    HOME: home, USERPROFILE: home, APPDATA: home, LOCALAPPDATA: home, XDG_CONFIG_HOME: home,
    PATH: home, TMPDIR: home, TEMP: home, TMP: home, NO_COLOR: "1", MOCK_USER: "Alice",
    ...(process.versions.electron ? { ELECTRON_RUN_AS_NODE: "1" } : {}),
    ...(process.platform === "win32" ? { SystemRoot: process.env.SystemRoot } : {}),
  };
  async function select(port) {
    env.MOCK_ORIGIN = "http://localhost:" + port;
    await writeFile(file, JSON.stringify({
      schemaVersion: 1, apiUrl: env.MOCK_ORIGIN + "/api/v1", accessToken: "sag_local_unused",
    }));
  }
  const trace = join(home, "requests.txt");
  const requests = async () => (await readFile(trace, "utf8")).split("\n").filter(Boolean);
  async function run(args, expectedError) {
    await writeFile(trace, "");
    const result = await exec(process.execPath, ["--import", keyring, "--import", preload, cli, ...args,
      ...(args.includes("--json") ? [] : ["--json"])], { cwd: home, env, windowsHide: true, timeout: 15000 })
      .catch(async error => {
        if (error.killed || !Number.isInteger(error.code) || error.code >= 90)
          assert.fail(args.join(" ") + " failed (" + (error.signal ?? error.code) +
            "). Requests: " + (await requests()).join(", "));
        return error;
      });
    assert.doesNotMatch(result.stdout + result.stderr, /sag_local_unused|fake-personal-/);
    const output = JSON.parse(result.stdout);
    assert.equal(output.error?.code, expectedError, result.stdout);
    assert.equal(output.ok, !expectedError);
    assert.equal(Boolean(result.code), Boolean(expectedError));
    return expectedError ? output.error : output.data;
  }
  await select(18171);
  return { env, select, run, requests };
}

test("no profile: discover the local API, authorize once and reuse that SAG user's own session", async t => {
  const { env, select, run, requests } = await fixture(t);
  const status = ["auth", "status"];
  const login = () => run(["auth", "login", "--name", env.MOCK_USER]);
  const list = ["source", "list"];
  const create = ["source", "create", "示例资料"];
  assert.equal((await run(status)).authenticated, false);
  for (const args of [list, create]) {
    const error = await run(args, "AUTH_REQUIRED");
    assert.match([error.message, error.hint].join(" "), /aimkb auth login/);
    assert.ok((await requests()).every(r => r === "GET /" || r === "GET /api/v1/auth/status"));
  }
  assert.equal((await login()).user.name, "Alice");
  assert.deepEqual(await requests(), [
    "GET /", "GET /api/v1/auth/status", "POST /api/v1/auth/login", "GET /api/v1/auth/me",
  ]);
  assert.equal((await run(status)).user.name, "Alice");
  assert.deepEqual(await run(list), []);
  const saved = await run(create);
  assert.equal(saved.outcome, "confirmed");
  assert.equal(saved.sourceId, "auto_source");
  assert.equal((await requests()).filter(r => r === "POST /api/v1/sources").length, 1);
  const original = env.MOCK_ORIGIN;
  const check = saved.checks[0];
  assert.equal(check, "aimkb --url " + original + " operation get " + saved.operationKey + " --json");

  await select(18172);
  assert.equal((await run(status)).authenticated, false);
  await run(list, "AUTH_REQUIRED");
  // The printed command must stay on the first port even after rediscovery.
  env.MOCK_ORIGIN = original;
  assert.equal((await run(check.split(" ").slice(1))).sourceId, saved.sourceId);
  await select(18171);
  assert.equal((await run(status)).user.name, "Alice");
  env.MOCK_USER = "Bob";
  assert.equal((await login()).user.name, "Bob");
  assert.equal((await run(status)).user.name, "Bob");
  await run(["operation", "get", saved.operationKey], "RESOURCE_NOT_FOUND");
});

test("no profile: failed discovery does not fall back to another service or credential", async t => {
  const { env, run, requests } = await fixture(t);
  env.MOCK_OFFLINE = "1";
  await run(["auth", "login", "--name", env.MOCK_USER], "NETWORK_UNREACHABLE");
  assert.deepEqual(await requests(), ["GET /"]);
});

const legacyKey = ref => JSON.stringify(["@zleap-ai/sag-cli", ref]);
const previousKey = ref => JSON.stringify(["@aim-lab/aimkb-cli", ref]);
const aimKey = ref => JSON.stringify(["@aimlab/aimkb-cli", ref]);

test("automatic discovery migrates only the matching login, then stops when it expires", async t => {
  const { env, run, requests } = await fixture(t);
  const id = createHash("sha256").update(env.MOCK_ORIGIN).digest("hex").slice(0, 16);
  const ref = "sag-cli/direct-" + id;
  const token = `fake-personal-${new URL(env.MOCK_ORIGIN).port}-${env.MOCK_USER}`;
  const keys = join(env.HOME, "keys.json");
  const other = { [legacyKey("sag-cli/other")]: "unrelated" };
  await writeFile(keys, JSON.stringify({ [legacyKey(ref)]: token, ...other }));
  assert.equal((await run(["auth", "status"])).user.name, env.MOCK_USER);
  assert.deepEqual(JSON.parse(await readFile(keys)), { [aimKey(ref)]: token, ...other });
  env.MOCK_EXPIRED = "1";
  const error = await run(["source", "create", "示例资料"], "AUTH_EXPIRED");
  assert.equal(error.status, 401);
  assert.match(error.hint, /aimkb auth login/);
  assert.deepEqual(await requests(), ["GET /", "GET /api/v1/auth/status", "GET /api/v1/auth/me"]);
});

test("profile migration preserves the old login on failure and logout cannot revive it", async t => {
  const { env, run } = await fixture(t);
  const { credentialRef: ref } = await run(["profile", "add", "work", env.MOCK_ORIGIN]);
  const keys = join(env.HOME, "keys.json");
  const token = `fake-personal-${new URL(env.MOCK_ORIGIN).port}-${env.MOCK_USER}`;
  const status = ["--profile", "work", "auth", "status"];
  const old = { [previousKey(ref)]: token, [legacyKey(ref)]: "stale" };
  await writeFile(keys, JSON.stringify(old));
  for (const failure of ["throw", "discard"]) {
    env.MOCK_KEYCHAIN_WRITE_FAILURE = failure;
    await run(status, "CONFIG_CONFLICT");
    assert.deepEqual(JSON.parse(await readFile(keys)), old);
  }
  delete env.MOCK_KEYCHAIN_WRITE_FAILURE;
  assert.equal((await run(status)).authenticated, true);
  assert.deepEqual(JSON.parse(await readFile(keys)), { [aimKey(ref)]: token, [legacyKey(ref)]: "stale" });
  // If an older CLI left a different login, the new one is authoritative.
  await writeFile(keys, JSON.stringify({ ...old, [previousKey(ref)]: "older", [aimKey(ref)]: token }));
  assert.equal((await run(status)).authenticated, true);
  env.MOCK_KEYCHAIN_DELETE_FAILURE = "1";
  await run(["auth", "logout"], "CONFIG_CONFLICT");
  assert.equal(JSON.parse(await readFile(keys))[aimKey(ref)], token);
  delete env.MOCK_KEYCHAIN_DELETE_FAILURE;
  assert.equal((await run(["auth", "logout"])).authenticated, false);
  assert.deepEqual(JSON.parse(await readFile(keys)), {});
  assert.equal((await run(status)).authenticated, false);
});

test("device migration checks the endpoint and preserves the complete session separately", async t => {
  const { env, run } = await fixture(t);
  const { credentialRef: ref } = await run(["profile", "add", "desk", env.MOCK_ORIGIN, "--auth-mode", "device"]);
  const keys = join(env.HOME, "keys.json");
  const device = ref + "/device";
  const session = { endpoint: "https://other.invalid/client/v1/api", pendingDevice: {
    deviceCode: "synthetic", codeVerifier: "synthetic", userCode: "example",
    verificationUri: env.MOCK_ORIGIN, expiresAt: "2099-01-01T00:00:00Z", interval: 5,
  } };
  const seed = () => writeFile(keys, JSON.stringify({
    [legacyKey(device)]: JSON.stringify(session), [legacyKey(ref)]: "separate",
  }));
  await seed();
  await run(["auth", "status"], "CONFIG_CONFLICT");
  assert.equal(JSON.parse(await readFile(keys))[legacyKey(device)], JSON.stringify(session));
  session.endpoint = env.MOCK_ORIGIN + "/client/v1/api";
  await seed();
  assert.equal((await run(["auth", "status"])).authenticated, false);
  assert.deepEqual(JSON.parse(await readFile(keys)), {
    [aimKey(device)]: JSON.stringify(session), [legacyKey(ref)]: "separate",
  });
  await run(["auth", "logout"]);
  assert.deepEqual(JSON.parse(await readFile(keys)), { [legacyKey(ref)]: "separate" });
});
