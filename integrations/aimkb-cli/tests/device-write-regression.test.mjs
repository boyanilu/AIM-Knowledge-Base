import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdtemp, rm, unlink, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { api, client, expires, info, session } from "./support/device.mjs";
import { mockSag } from "./support/mock-sag.mjs";

const profile = { apiBasePath: api, authMode: "device" };
const create = ["source", "create", "Synthetic source", "--json"];

function check(result, exitCode = 0, errorCode) {
  assert.doesNotMatch(result.stdout + result.stderr, /mock-sag-only|authorization:|bearer |device-(?:refresh|expired|rotated)-only|test-ticket|test-device/i);
  const response = JSON.parse(result.stdout);
  assert.equal(response.schema, "aimkb.cli.v1");
  assert.equal(result.code, exitCode, result.stdout);
  assert.equal(response.ok, exitCode === 0);
  assert.equal(response.error?.code, errorCode);
  return response.data;
}

// The mock runner supplies a synthetic token for an already authorized device.
// Check the public and authenticated routes without touching a real session store.
test("client-v1 uses the active session and original SDK operation and business paths", async t => {
  const operation = { operation_id: "test-op", status: "pending", http_status: null, response: null };
  const calls = [];
  const { run } = await mockSag(t, ({ method, path }, authenticated) => {
    calls.push([method, path, authenticated]);
    if (path === client + "/session") return { body: session };
    if (path === client + "/operations/test-operation-01") return { body: operation };
    if (path === profile.apiBasePath + "/sources") return { body: [] };
    // A server not speaking client-v1 must fail SDK validation before a write
    // can be journaled or attempted, even when the session itself was valid.
    if (path === client + "/info") return { body: { ...info, protocol: "legacy" } };
    return { status: 404 };
  }, { profile });
  const auth = check(await run("auth", "status", "--json"));
  assert.equal(auth.authenticated, true);
  assert.equal(auth.user.id, session.user.id);
  assert.deepEqual(check(await run("operation", "get", "test-operation-01", "--json")), operation);
  assert.deepEqual(check(await run("source", "list", "--json")), []);
  check(await run(...create), 70, "INVALID_RESPONSE");
  assert.deepEqual(calls, [
    ["GET", client + "/session", true],
    ["GET", client + "/operations/test-operation-01", true],
    ["GET", profile.apiBasePath + "/sources", true],
    ["GET", client + "/session", true],
    ["GET", client + "/info", false],
  ]);
});

test("a headless device write refreshes the saved session once and persists the rotation", async t => {
  let challenge;
  const directory = await mkdtemp(join(tmpdir(), "sag-session-"));
  t.after(() => rm(directory, { recursive: true, force: true }));
  const sessionFile = join(directory, "private", "session.json");
  const rotated = { ...session, generation: session.generation + 1 };
  const { run, origin, requests } = await mockSag(t, ({ method, path, body, operationKey }, authenticated) => {
    if (authenticated) {
      if (path === client + "/session") return { body: rotated };
      if (method === "POST" && path === api + "/sources" && operationKey) return { status: 201, body: {
        id: "created", name: body.name, description: "", source_type: "document", connector_kind: "file_upload",
        status: "active", document_count: 0, chunk_count: 0, event_count: 0,
        created_at: expires, updated_at: expires,
      } };
      return { status: 403 };
    }
    if (path === client + "/info") return { body: info };
    if (path === client + "/device/code") {
      challenge = body.code_challenge;
      return { body: { device_code: "test-device", user_code: "TEST",
        verification_uri: origin + "/approve", expires_in: 120, interval: 0 } };
    }
    if (method !== "POST" || path !== client + "/token") return { status: 404 };
    if (body.grant_type === "refresh_token") {
      if (body.refresh_token !== "device-refresh-only" || !operationKey) return { status: 400 };
      return { body: { ...rotated, token_type: "Bearer",
        access_token: "mock-sag-only", refresh_token: "device-rotated-only" } };
    }
    if (body.device_code === "test-device") return { body: { exchange_ticket: "test-ticket", expires_in: 120 } };
    if (body.exchange_ticket !== "test-ticket" ||
        createHash("sha256").update(body.code_verifier ?? "").digest("base64url") !== challenge)
      return { status: 400 };
    // Only the rotated access token is accepted by the mock.
    return { body: { ...session, token_type: "Bearer", access_expires_at: "2000-01-01T00:00:00Z",
      access_token: "device-expired-only", refresh_token: "device-refresh-only" } };
  }, { profile: { ...profile, credentialStore: "file", sessionFile }, journal: true });
  const result = await run("--profile", "mock", "--json", "auth", "login", "--no-browser");
  assert.equal(check(result).authenticated, true);
  assert.match(result.stderr, /Approve TEST at /);
  const saved = check(await run("--profile=mock", ...create));
  assert.equal(saved.id, "created");
  const status = check(await run("--profile", "mock", "--json", "auth", "status"));
  assert.equal(status.user.id, session.user.id);
  assert.equal(status.generation, rotated.generation);
  assert.deepEqual(requests.map(r => r.path), [
    "/info", "/device/code", "/token", "/token",
    "/token", "/session", "/info", "/api/sources", "/session",
  ].map(p => client + p));
  assert.equal(requests[1].body.client_name, "AIM-KB CLI");
  assert.equal(requests[1].body.code_challenge_method, "S256");
});

test("an expired static token stops before discovery or any legacy fallback", async t => {
  const { run, requests } = await mockSag(t, () => ({
    status: 401, body: { error: { code: "expired_token", message: "Expired mock-sag-only" } },
  }), { profile });
  check(await run(...create), 20, "AUTH_EXPIRED");
  assert.deepEqual(requests, [{ method: "GET", path: client + "/session", body: null }]);
});

test("existing legacy write commands still reject an authenticated loopback profile", async t => {
  const { run, requests, home } = await mockSag(t, () => ({ status: 500 }),
    { profile: { authMode: "legacy", apiBasePath: "/api/v1" } });
  const file = join(home, "synthetic.txt");
  await writeFile(file, "Synthetic sample");
  try {
    for (const args of [
      create,
      ["document", "ingest", "--source", "A", "--text", "sample", "--json"],
      ["document", "upload", file, "--source", "A", "--json"],
      ["document", "reprocess", "D", "--source", "A", "--json"],
      ["document", "delete", "D", "--source", "A", "--yes", "--json"],
    ]) {
      const result = await run(...args);
      check(result, 2, "INVALID_ARGUMENT");
      assert.match(JSON.parse(result.stdout).error.message, /client-v1/);
    }
  } finally {
    await unlink(file);
  }
  assert.deepEqual(requests, []);
});
