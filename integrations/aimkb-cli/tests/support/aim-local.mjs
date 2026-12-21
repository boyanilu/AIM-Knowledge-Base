import assert from "node:assert/strict";
import { readFile, rm, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { mockSag } from "./mock-sag.mjs";

const name = "模拟验收库-13";
const routes = "/api/v1/sources";
const source = {
  id: "mock_source_013", name, description: "", connector_kind: "file_upload", source_type: "document",
  status: "active", document_count: 0, chunk_count: 0, event_count: 0,
  created_at: "2026-12-15T01:00:00Z", updated_at: "2026-12-15T01:00:00Z",
};
const detail = routes + "/" + source.id;
const preflight = ["/", "/api/v1/auth/status", "/api/v1/auth/me"];
const synthetic = "simulated.local.session";
const sensitive = /simulated\.local|mock-sag-only|Bearer |Authorization|private-response|test-credential/i;
const moduleUrl = code => "data:text/javascript," + encodeURIComponent(code);

function mockPreload(credentialRef, environmentProfile) {
  // A fallback to a different profile's credential must not pass this test.
  const keyring = moduleUrl("export class Entry { constructor(service, account) { this.account = account; }" +
    "getPassword() { return this.account === " + JSON.stringify(credentialRef) +
    " ? " + JSON.stringify(synthetic) + " : null; } }");
  const loader = moduleUrl("export async function resolve(s,c,n) {return s === '@napi-rs/keyring' ?" +
    "{shortCircuit:true,url:" + JSON.stringify(keyring) + "} : n(s,c);}");
  return moduleUrl("import {register} from 'node:module';register(" + JSON.stringify(loader) + ");" +
    (environmentProfile ? "process.env.SAG_PROFILE=" + JSON.stringify(environmentProfile) + ";" : "") +
    "(" + redirectToMock.toString() + ")(" + JSON.stringify(synthetic) + ");");
}

// Only the child sees this fake keyring. Replace the fixed origin with the
// ephemeral mock listener. No request can reach the live port or follow a redirect.
function redirectToMock(token) {
  const mock = new URL(process.env.SAG_URL);
  if (mock.hostname !== "127.0.0.1" || mock.protocol !== "http:" || !mock.port || mock.port === "8000") process.exit(91);
  delete process.env.SAG_URL;
  delete process.env.SAG_TOKEN;
  const send = globalThis.fetch;
  globalThis.fetch = async (url, init) => {
    const target = new URL(url);
    if (target.origin !== "http://127.0.0.1:8000" || !["manual", "error"].includes(init.redirect)) process.exit(92);
    const headers = new Headers(init.headers);
    const auth = !["/", "/api/v1/auth/status", "/api/v1/system/capabilities"].includes(target.pathname);
    if (headers.get("authorization") !== (auth ? "Bearer " + token : null)
      || headers.has("idempotency-key")) process.exit(93);
    if (auth) headers.set("authorization", "Bearer mock-sag-only");
    return send(mock.origin + target.pathname + target.search, { ...init, headers });
  };
}

function mockAimLocal(t, respond, connectionMs, uploadMs, cancelAfter) {
  return mockNamedLocal(t, { profileName: "aim-local", current: true, connectionMs, uploadMs, cancelAfter }, respond);
}

async function mockNamedLocal(t, {
  profileName, current = false, viaEnvironment = false, serverMode = "local",
  credentialRef = "sag-cli/" + profileName, connectionMs = 5000, uploadMs = 3000, cancelAfter,
}, respond = () => undefined) {
  const nodeArgs = ["--import", mockPreload(credentialRef, viaEnvironment ? profileName : undefined)];
  if (cancelAfter) {
    // Exercise the compiled CLI's signal handler without signalling the test runner on Windows.
    nodeArgs.push("--import", moduleUrl("const send=globalThis.fetch;globalThis.fetch=async (url,init)=>{" +
      "const result=await send(url,init);if(new URL(url).pathname===" + JSON.stringify(cancelAfter) +
      ")setTimeout(()=>process.emit('SIGINT'),60);return result;}"));
  }
  const rows = [];
  let mock;
  t.after(async () => {
    if (!mock) return;
    for (const file of ["config.yaml", "local-operations.json"]) await rm(join(mock.home, file), { force: true });
  });
  // Allow process startup, session checks and file hashing before the upload timer starts.
  const childTimeoutMs = 15_000 + uploadMs;
  mock = await mockSag(t, (req, authenticated) => {
    const { method, path, body } = req;
    if (method === "GET" && path === "/") return { body: { name: "SAG", version: "0.0.4", docs: "/docs" } };
    if (method === "GET" && path === preflight[1])
      return { body: { mode: serverMode, registration_required: false, registration_open: false } };
    if (method === "GET" && path === "/api/v1/system/capabilities") return respond(req, rows) ?? { status: 404 };
    if (!authenticated) return { status: 401 };
    if (method === "GET" && path === preflight[2])
      return { body: { id: "mock_user", email: "", name: "Test", created_at: source.created_at } };
    const custom = respond(req, rows);
    if (custom) return custom;
    if (method === "GET" && path === routes) return { body: rows };
    if (method === "POST" && path === routes) {
      const row = { ...source, name: body.name, description: body.description };
      rows.push(row);
      return { status: 201, body: { ...row, extra: "private-response" } };
    }
    if (path === detail && method === "GET" && rows.length) return { body: rows[0] };
    if (path === detail + "/documents" && method === "GET") return { body: [] };
    return { status: 404 };
  }, { nodeArgs, childTimeoutMs });
  const profile = {
    url: "http://127.0.0.1:8000", credentialRef, apiBasePath: "/api/v1",
    deployment: "standard", authMode: "legacy", credentialStore: "keychain",
    timeouts: { connectionMs, retrievalMs: 3000, uploadMs, jobWaitMs: 3000 },
  };
  await writeFile(join(mock.home, "config.yaml"), JSON.stringify({
    version: 2, ...(current ? { currentProfile: profileName } : {}), profiles: { [profileName]: profile },
  }));
  return {
    ...mock, rows,
    journal: () => readFile(join(mock.home, "local-operations.json"), "utf8"),
    writes: () => mock.requests.filter(r => r.method !== "GET"),
    paths: () => mock.requests.map(r => r.path),
  };
}

function json(result, exit = 0, code) {
  assert.doesNotMatch(result.stdout + result.stderr, sensitive);
  assert.equal(result.code, exit, (result.stdout + result.stderr).slice(0, 400));
  const output = JSON.parse(result.stdout);
  assert.equal(output.schema, "aimkb.cli.v1");
  assert.equal(output.ok, exit === 0);
  assert.equal(output.error?.code, code);
  return exit === 0 ? output.data : output.error;
}

export { mockAimLocal, mockNamedLocal, json, preflight, source, routes, detail };
