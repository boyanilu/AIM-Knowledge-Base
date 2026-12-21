import assert from "node:assert/strict";
import test from "node:test";
import { mockSag } from "./support/mock-sag.mjs";

const moduleUrl = code => "data:text/javascript," + encodeURIComponent(code);
const profile = { authMode: "legacy", credentialRef: "sag-cli/mock" };
const user = { id: "test-user", name: "Test", email: "", created_at: "2026-01-01T00:00:00Z" };
const missing = "throw new Error('synthetic-secret');";
const connector = "sag_local_synthetic";

// Replace the optional native module before CLI startup. The child has no
// access to host credentials, even when the module import itself succeeds.
function preload(keyring, token, extra = "") {
  const loader = moduleUrl("export async function resolve(s,c,n){return s==='@napi-rs/keyring'?" +
    "{shortCircuit:true,url:" + JSON.stringify(moduleUrl(keyring)) + "}:n(s,c)}");
  const setup = "import {register} from 'node:module';register(" + JSON.stringify(loader) + ");" +
    (token ? "process.env.SAG_TOKEN=" + JSON.stringify(token) + ";" : "delete process.env.SAG_TOKEN;") +
    "import os from 'node:os';os.userInfo=()=>({homedir:process.cwd()});process.env.SAG_DEBUG='1';" + extra;
  return ["--import", moduleUrl(setup)];
}

function check(result, exitCode = 0, code) {
  assert.doesNotMatch(result.stdout + result.stderr, /synthetic-secret|private-account|mock-sag-only|sag_local_/);
  assert.equal(result.code, exitCode, result.stdout);
  const output = JSON.parse(result.stdout);
  assert.equal(output.error?.code, code);
  return output.error ?? output.data;
}

test("name login requires persistent credentials before remote login or local discovery", async t => {
  const remote = "https://sag.example.invalid";
  const { run, origin } = await mockSag(t, assert.fail, {
    profile: { ...profile, url: remote },
    nodeArgs: preload(missing, undefined, "globalThis.fetch=()=>process.exit(91);"),
  });
  for (const selector of [["--url", remote], ["--profile", "mock"], ["--url", origin]]) {
    const error = check(await run(...selector, "auth", "login", "--name", "Test", "--json"), 50, "CONFIG_CONFLICT");
    assert.match(error.hint, /keychain/i);
  }
});

test("a personal token works with a default profile and missing keychain, but conflicts with --profile", async t => {
  const { run, requests } = await mockSag(t, ({ path }, authenticated) => {
    if (!authenticated) return { status: 401 };
    return { body: path === "/api/v1/auth/me" ? user : [] };
  }, { profile, nodeArgs: preload(missing, "mock-sag-only") });
  assert.equal(check(await run("auth", "login", "--json")).authenticated, true);
  assert.deepEqual(check(await run("source", "list", "--json")), []);
  check(await run("--profile", "mock", "source", "list", "--json"), 50, "CONFIG_CONFLICT");
  assert.deepEqual(requests.map(r => r.path), ["/api/v1/auth/me", "/api/v1/sources"]);
});

test("keychain read, save and delete failures have safe diagnostics even with SAG_DEBUG", async t => {
  const broken = `
    function fail() { throw new Error("private-account synthetic-secret"); }
    export class Entry {
      getPassword() { if (process.argv.includes("status")) fail(); return null; }
      setPassword() { fail(); }
      deletePassword() { fail(); }
    }`;
  const { run, requests } = await mockSag(t, ({ path }) => {
    if (path === "/") return { body: { name: "SAG" } };
    if (path === "/api/v1/auth/status") return { body: { mode: "local" } };
    if (path === "/api/v1/auth/login") return { body: { access_token: "synthetic-secret", user } };
    if (path === "/api/v1/auth/me") return { body: user };
    return { status: 404 };
  }, { profile, nodeArgs: preload(broken) });
  const result = await run("auth", "status");
  assert.equal(result.code, 50);
  assert.match(result.stderr, /CONFIG_CONFLICT.*keychain/i);
  assert.doesNotMatch(result.stdout + result.stderr, /private-account|synthetic-secret/);
  for (const args of [["login", "--name", "Test"], ["logout"]]) {
    const error = check(await run("auth", ...args, "--json"), 50, "CONFIG_CONFLICT");
    assert.match(error.hint, /unlock.*keychain/i);
  }
  assert.deepEqual(requests.map(r => r.path), ["/", "/api/v1/auth/status", "/api/v1/auth/login", "/api/v1/auth/me"]);
});

test("connector tokens cannot authorize personal reads or status and can be removed", async t => {
  const saved = `export class Entry {
    getPassword() { return "${connector}"; }
    deletePassword() { return true; }
  }`;
  for (const token of [connector, undefined]) {
    const { run, requests } = await mockSag(t, () => ({ status: 401 }), { profile, nodeArgs: preload(saved, token) });
    check(await run("source", "list", "--json"), 20, "AUTH_REQUIRED");
    check(await run("auth", "status", "--json"), 20, "AUTH_REQUIRED");
    if (!token) assert.equal(check(await run("auth", "logout", "--json")).authenticated, false);
    assert.deepEqual(requests, []);
  }
});
