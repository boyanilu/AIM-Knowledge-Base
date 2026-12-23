import assert from "node:assert/strict";
import test from "node:test";
import { client, info, session } from "./support/device.mjs";
import { mockSag } from "./support/mock-sag.mjs";

const source = {
  id: "A", name: "Sample A", description: "", source_type: "document", connector_kind: "file_upload",
  status: "active", document_count: 0, chunk_count: 0, event_count: 0,
  created_at: "2026-01-01T00:00:00Z", updated_at: "2026-01-01T00:00:00Z",
};
const reasons = {
  multi_jev: { reason: "jev_not_configured", message: "JEV is not configured" },
};
const server = {
  search_strategy: "vector", search_strategies: ["vector", "multi", "multi_es_fast"],
  search_strategies_disabled: reasons, image_embedding_enabled: false,
  max_upload_mb: 48, allowed_upload_exts: [".md", ".pdf"],
};
const connector = {
  defaultSourceId: "A", capabilities: ["sources.list", "knowledge.read", "documents.upload"],
  upload: { maxMb: 24, extensions: ["pdf"] },
};
const privateData = {
  token: "private-value", authorization: "Bearer mock-sag-only", api_key: "private-value",
  session: { access_token: "private-value", refresh_token: "private-value" },
};
const sourcesPath = "/api/v1/sources";
const infoPath = "/api/v1/system/capabilities";
const dshPath = "/api/v1/system/dsh";

function assertSafe(result) {
  assert.doesNotMatch(result.stdout + result.stderr,
    /mock-sag-only|private-value|authorization|bearer|access_token|refresh_token|api_key|set-cookie|eyJ/i);
}
function success(result) {
  assertSafe(result);
  assert.equal(result.code, 0);
  const output = JSON.parse(result.stdout);
  assert.equal(output.schema, "aimkb.cli.v1");
  assert.equal(output.ok, true);
  return output.data;
}
function failure(result, exitCode, code) {
  assertSafe(result);
  assert.equal(result.code, exitCode);
  const output = JSON.parse(result.stdout);
  assert.equal(output.schema, "aimkb.cli.v1");
  assert.equal(output.ok, false);
  assert.equal(output.error.code, code);
  return output.error;
}
function assertRoutes(requests, expected) {
  assert.ok(requests.every((r) => r.method === "GET" && r.body === null));
  assert.deepEqual(requests.map((r) => r.path).sort(), [...expected].sort());
}

test("local capabilities separate server, connector, verified grants and CLI support", async (t) => {
  const auth = {};
  const { run, requests } = await mockSag(t, ({ path }, authenticated) => {
    auth[path] = authenticated;
    if (path === sourcesPath) return { body: [source, { ...source, id: "B", status: "deleting" },
      { ...source, id: "C", status: "delete_failed" }] };
    if (path === infoPath) return { body: { ...server, ...privateData } };
    if (path === dshPath) return { body: { ...connector, ...privateData } };
    return { status: 404 };
  });
  const data = success(await run("capabilities", "--json"));
  assertRoutes(requests, [sourcesPath, infoPath, dshPath]);
  assert.equal(requests[0].path, sourcesPath);
  assert.deepEqual(auth, { [sourcesPath]: true, [infoPath]: false, [dshPath]: true });
  assert.equal(data.mode, "legacy");
  assert.equal(data.status, "connected");
  assert.equal(data.sourceCount, 3);
  assert.equal(data.searchableSourceCount, 1);
  assert.deepEqual(data.server, {
    status: "available", defaultStrategy: "vector",
    searchStrategies: server.search_strategies, disabledStrategies: reasons,
    imageEmbeddingEnabled: false, upload: { maxMb: 48, extensions: [".md", ".pdf"] },
  });
  assert.deepEqual(data.connector, { status: "available", defaultSourceStatus: "available", ...connector });
  assert.equal(data.permissions["sources.list"], "allowed");
  assert.equal(data.permissions["documents.upload"], "unknown");
  assert.equal(data.permissions["knowledge.search"], "unknown");
  assert.deepEqual(data.cli.searchStrategies, ["vector", "multi", "multi_es_fast", "multi_jev"]);
  assert.ok(!data.cli.clientV1Only.includes("documents.upload"));
  assert.ok(data.cli.implemented.includes("documents.upload"));
  assert.ok(!data.cli.clientV1Only.includes("documents.ingest"));
  assert.ok(data.cli.implemented.includes("documents.ingest"));
  assert.equal(data.permissions["documents.ingest"], "unknown");
  assert.ok(!data.cli.clientV1Only.includes("documents.reprocess"));
  assert.ok(data.cli.implemented.includes("documents.reprocess"));
  assert.equal(data.permissions["documents.reprocess"], "unknown");
  assert.ok(data.cli.implemented.includes("documents.delete"));
  assert.ok(!data.cli.clientV1Only.includes("documents.delete"));
  assert.equal(data.permissions["documents.delete"], "unknown");
  assert.ok(data.cli.implemented.includes("sources.create"));
  assert.ok(!data.cli.clientV1Only.includes("sources.create"));
  assert.equal(data.permissions["sources.create"], "unknown");
  assert.ok(data.cli.implemented.includes("knowledge.read"));
  assert.ok(!data.cli.notImplemented.includes("knowledge.read"));
  assert.equal(data.permissions["knowledge.read"], "unknown");
  assert.ok(data.cli.implemented.includes("knowledge.search"));
  const text = await run("capabilities");
  assertSafe(text);
  assert.equal(text.code, 0);
  for (const fragment of ["legacy", "3 visible", "multi_jev", "jev_not_configured", "48 MiB", "25 MiB",
    "Image embedding: disabled", "Default source: A", "permissions unknown"]) {
    assert.ok(text.stdout.includes(fragment), fragment);
  }
  assertRoutes(requests.slice(3), [sourcesPath, infoPath, dshPath]);
});

test("empty sources, absent fields and explicit empty/false values are distinct", async (t) => {
  const { run } = await mockSag(t, ({ path }) => {
    if (path === sourcesPath) return { body: [] };
    if (path === infoPath) return { body: { search_strategies: [], search_strategies_disabled: {} } };
    return { body: { defaultSourceId: null, upload: { maxMb: 0 } } };
  });
  const data = success(await run("--json", "capabilities"));
  assert.equal(data.status, "connected");
  assert.equal(data.sourceCount, 0);
  assert.equal(data.searchableSourceCount, 0);
  assert.equal(data.permissions["sources.list"], "allowed");
  assert.equal(data.server.status, "available");
  assert.equal(data.server.imageEmbeddingEnabled, null);
  assert.deepEqual(data.server.searchStrategies, []);
  assert.deepEqual(data.server.disabledStrategies, {});
  assert.equal(data.server.upload.maxMb, null);
  assert.equal(data.connector.defaultSourceStatus, "unset");
  assert.equal(data.connector.capabilities, null);
  assert.deepEqual(data.connector.upload, { maxMb: 0, extensions: null });
});

for (const [status, expected] of [
  [404, "missing"], [405, "missing"], [401, "auth_required"], [403, "permission_denied"], [503, "unavailable"],
]) {
  test("optional HTTP " + status + " only affects the probed endpoints", async (t) => {
    const { run, requests } = await mockSag(t, ({ path }) => path === sourcesPath
      ? { body: [source] } : { status, body: { message: "private-value" } });
    const data = success(await run("capabilities", "--json"));
    assertRoutes(requests, [sourcesPath, infoPath, dshPath]);
    assert.equal(data.status, "connected");
    assert.equal(data.server.status, expected);
    assert.equal(data.connector.status, expected);
    assert.equal(data.connector.defaultSourceStatus, "unknown");
    assert.equal(data.server.disabledStrategies, null);
    assert.equal(data.permissions["documents.upload"], "unknown");
    assert.equal(data.permissions["sources.list"], "allowed");
  });
}

test("a missing system endpoint preserves usable connector data; private default IDs stay hidden", async (t) => {
  const { run } = await mockSag(t, ({ path }) => {
    if (path === sourcesPath) return { body: [source] };
    if (path === infoPath) return { status: 404 };
    return { body: { ...connector, defaultSourceId: "private-value" } };
  });
  const data = success(await run("capabilities", "--json"));
  assert.equal(data.server.status, "missing");
  assert.equal(data.connector.defaultSourceId, null);
  assert.equal(data.connector.defaultSourceStatus, "unavailable");
  assert.deepEqual(data.connector.upload, connector.upload);
});

test("optional malformed data, echoed secrets and a redirect never escape the probe", async (t) => {
  const { run, requests } = await mockSag(t, ({ path }) => {
    if (path === sourcesPath) return { body: [source] };
    if (path === dshPath) return { status: 302, headers: { Location: "/unexpected" } };
    return { body: {
      ...server, image_embedding_enabled: true, search_strategy: "mock-sag-only",
      search_strategies_disabled: {
        multi: { reason: "unavailable", message: "Authorization: Bearer private-value" },
        multi_jev: { reason: "jev_not_configured", message: "Set-Cookie: sid=private-value" },
        multi_es_fast: { reason: "vector_provider_lacks_lexical", message: "eyJtest.fake.value" },
      },
      allowed_upload_exts: [{ api_key: "private-value" }],
    } };
  });
  const data = success(await run("capabilities", "--json"));
  assertRoutes(requests, [sourcesPath, infoPath, dshPath]);
  assert.equal(data.server.defaultStrategy, null);
  assert.equal(data.server.disabledStrategies.multi.message, null);
  assert.equal(data.server.disabledStrategies.multi_jev.reason, "jev_not_configured");
  assert.match(data.server.disabledStrategies.multi_es_fast.message, /BM25/);
  assert.equal(data.server.imageEmbeddingEnabled, true);
  assert.equal(data.server.upload.extensions, null);
  assert.equal(data.connector.status, "unavailable");
});

test("client-v1 with an API prefix never falls back to ordinary system routes", async (t) => {
  const basePath = "/app/client/v1/api";
  const { run, requests } = await mockSag(t, () => ({ body: [source] }), { basePath });
  const data = success(await run("capabilities", "--json"));
  assertRoutes(requests, [basePath + "/sources"]);
  assert.equal(data.mode, "client-v1");
  assert.equal(data.sourceCount, 1);
  assert.equal(data.server.status, "unsupported");
  assert.equal(data.connector.status, "unsupported");
  assert.equal(data.server.upload.maxMb, null);
  assert.equal(data.cli.clientV1UploadMaxMiB, 25);
  assert.equal(data.server.imageEmbeddingEnabled, null);
  assert.equal(data.permissions["documents.upload"], "unknown");
});

test("client-v1 rejects forbidden access without probing a session or switching protocols", async (t) => {
  const profile = { apiBasePath: "/client/v1/api", authMode: "device" };
  const { run, requests } = await mockSag(t, () => ({ status: 403, body: privateData }), { profile });
  const error = failure(await run("capabilities", "--json"), 21, "PERMISSION_DENIED");
  assert.equal(error.details.mode, "client-v1");
  assertRoutes(requests, ["/client/v1/api/sources"]);
});

test("bad connector response does not erase server capabilities", async (t) => {
  const { run } = await mockSag(t, ({ path }) => {
    if (path === sourcesPath) return { body: [source] };
    if (path === infoPath) return { body: server };
    return { body: ["invalid"] };
  });
  const data = success(await run("capabilities", "--json"));
  assert.equal(data.connector.status, "invalid_response");
  assert.equal(data.server.status, "available");
  assert.deepEqual(data.server.searchStrategies, server.search_strategies);
});

for (const [status, exitCode, code] of [[401, 20, "AUTH_REQUIRED"], [403, 21, "PERMISSION_DENIED"]]) {
  test("required source list HTTP " + status + " preserves exit and suppresses unsafe metadata", async (t) => {
    const { run, requests } = await mockSag(t, () => ({
      status, headers: { "x-request-id": "private-value" },
      body: { error: { message: "private-value", code: "private-value", hint: "private-value", ...privateData } },
    }));
    const error = failure(await run("capabilities", "--json"), exitCode, code);
    assert.equal(error.status, status);
    if (status === 401) assert.match(error.hint, /aimkb auth login/);
    else assert.equal(error.hint, undefined);
    assert.equal(error.details.status, "reachable");
    assert.equal(error.details.sourceCount, null);
    assert.equal(error.details.permissions["sources.list"], status === 403 ? "denied" : "unknown");
    assertRoutes(requests, [sourcesPath]);
    const human = await run("capabilities");
    assertSafe(human);
    assert.equal(human.code, exitCode);
    assert.equal(human.stdout, "");
    assert.ok(human.stderr.includes(code));
    assert.equal(human.stderr.includes("aimkb auth login"), status === 401);
    assertRoutes(requests.slice(1), [sourcesPath]);
  });
}

test("unreachable service is distinct from a responding empty library", async (t) => {
  const { run, requests } = await mockSag(t, () => ({}), { offline: true });
  const error = failure(await run("capabilities", "--json"), 10, "NETWORK_UNREACHABLE");
  assert.equal(error.details.status, "unreachable");
  assert.equal(error.details.sourceCount, null);
  assert.deepEqual(requests, []);
});

test("profile deadline covers response bodies for SDK and prefixed local connector", async (t) => {
  const profile = {
    apiBasePath: "/app/api/v1",
    timeouts: { connectionMs: 400, retrievalMs: 2000, uploadMs: 2000, jobWaitMs: 2000 },
  };
  const { run, requests } = await mockSag(t, ({ path }) =>
    path.endsWith("/sources") ? { body: [source] } : { stall: true }, { profile });
  const data = success(await run("capabilities", "--json"));
  assertRoutes(requests, [sourcesPath, infoPath, dshPath].map((path) => "/app" + path));
  assert.equal(data.status, "connected");
  assert.equal(data.server.status, "timeout");
  assert.equal(data.connector.status, "timeout");
});

test("timeout while listing sources does not claim the service is offline", async (t) => {
  const profile = { timeouts: { connectionMs: 400, retrievalMs: 2000, uploadMs: 2000, jobWaitMs: 2000 } };
  const { run, requests } = await mockSag(t, () => ({ stall: true }), { profile });
  const error = failure(await run("capabilities", "--json"), 10, "REQUEST_TIMEOUT");
  assert.equal(error.details.status, "timeout");
  assertRoutes(requests, [sourcesPath]);
});

const doctorRoutes = {
  "/": { name: "SAG", version: "0.0.4", docs: "/docs" },
  "/api/v1/system/ready": { status: "ready", db: true },
  "/api/v1/auth/me": { id: "user", email: "user@example.invalid", name: "Tester" },
  [sourcesPath]: [source],
  "/api/v1/sources/A/documents": [],
};

test("source list and doctor preserve their JSON data shapes", async (t) => {
  const { run, requests } = await mockSag(t, ({ path }) => ({ body: doctorRoutes[path] }));
  assert.deepEqual(success(await run("source", "list", "--json")), [source]);
  assertRoutes(requests, [sourcesPath]);
  const doctor = success(await run("doctor", "--json"));
  assert.equal(doctor.sagVersion, "0.0.4");
  assert.equal(doctor.summary.sources, 1);
  assert.equal(doctor.summary.documents, 0);
  assert.deepEqual(doctor.checks.map(c => c.name), ["service", "readiness", "authentication", "sources", "documents"]);
  assert.equal(doctor.checks[0].code, "SAG_REACHABLE");
  assert.equal(doctor.checks.at(-1).code, "NO_DOCUMENTS");
  assertRoutes(requests.slice(1), Object.keys(doctorRoutes));
});

test("doctor distinguishes pausing and deletion states from ready documents", async (t) => {
  const statuses = ["pausing", "deleting", "delete_failed"];
  const documents = statuses.map((status, index) => ({
    id: "D" + index, source_id: "B", filename: "sample.txt", content_type: "text/plain", size_bytes: 1,
    status, chunk_count: 0, event_count: 0, progress: 0, token_usage: 0, error: null,
    created_at: source.created_at, updated_at: source.updated_at,
  }));
  const routes = {
    ...doctorRoutes,
    [sourcesPath]: [source, { ...source, id: "B", document_count: documents.length }],
    "/api/v1/sources/B/documents": documents,
  };
  const { run } = await mockSag(t, ({ path }) => ({ body: routes[path] }));
  const doctor = success(await run("doctor", "--json"));
  const check = doctor.checks.find(item => item.name === "documents");
  assert.equal(doctor.status, "warn");
  assert.equal(check.code, "DOCUMENTS_PROCESSING");
  assert.match(check.hint, /--source B/);
  for (const status of statuses) {
    assert.equal(doctor.summary.documentStatuses[status], 1);
    assert.ok(check.detail.includes("1 " + status));
  }
  for (const document of documents) document.status = "ready";
  assert.equal(success(await run("doctor", "--json")).status, "pass");
});

test("existing device doctor still uses its info and session checks", async (t) => {
  const profile = { apiBasePath: info.api_base_path, authMode: "device" };
  const { run, requests } = await mockSag(t, ({ path }) =>
    ({ body: path.endsWith("/info") ? info : session }), { profile });
  const doctor = success(await run("doctor", "--json"));
  assert.equal(doctor.protocol, "client-v1");
  assert.deepEqual(doctor.checks.map((check) => check.code), ["CLIENT_V1", "SESSION_ACTIVE"]);
  assertRoutes(requests, [client + "/info", client + "/session"]);
});
