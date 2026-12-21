import assert from "node:assert/strict";
import test from "node:test";
import { detail, mockAimLocal, source } from "./support/aim-local.mjs";
import { version } from "./support/entry.mjs";
import { mockSag } from "./support/mock-sag.mjs";

function ndjson({ code, stdout }, operation, exit = 0) {
  assert.equal(code, exit);
  const record = JSON.parse(stdout);
  assert.equal(record.schema, "aimkb.skill.ndjson.v1");
  assert.equal(record.operation, operation);
  assert.equal(record.event, exit ? "failed" : "completed");
  return exit ? record.error : record.data;
}

test("the personal executable only exposes direct CLI commands", async t => {
  const { run, requests } = await mockSag(t, () => ({ status: 500 }));
  const help = await run("--help");
  assert.equal(help.code, 0);
  assert.match(help.stdout, /^Usage: aimkb /);
  assert.equal((await run("version")).stdout.trim(), "aimkb " + version);
  assert.match(help.stdout, /read-chunk/);
  assert.doesNotMatch(help.stdout, /\b(?:agent|mcp|skill)\b/i);
  for (const command of ["agent", "mcp", "skill"]) {
    const result = await run("--json", command, "list");
    assert.equal(result.code, 2);
    assert.equal(JSON.parse(result.stdout).error.code, "INVALID_ARGUMENT");
  }
  assert.deepEqual(requests, []);
});

test("NDJSON keeps a single terminal record for version, list and argument failures", async t => {
  const { run } = await mockSag(t, () => ({ body: [] }));
  assert.deepEqual(ndjson(await run("--output", "ndjson", "version"), "version"), { name: "aimkb", version });
  assert.deepEqual(ndjson(await run("source", "list", "--output=ndjson"), "source"), { items: [] });
  const error = ndjson(await run("search", "--output=ndjson"), "search", 2);
  assert.equal(error.code, "INVALID_ARGUMENT");
  assert.equal(error.retryable, false);
});

test("JSON and NDJSON redact every authorization scheme and inline bearer credentials", async t => {
  const headers = [
    { Authorization: "Basic private-basic", authorization: "Bearer private-token private-tail" },
    { AUTHORIZATION: "private-opaque", note: "received Bearer private-inline" },
  ];
  const { run } = await mockSag(t, () => ({ body: [{ ...source, headers }] }));
  for (const format of ["--json", "--output=ndjson"]) {
    const result = await run("source", "list", format);
    assert.equal(result.code, 0);
    assert.doesNotMatch(result.stdout + result.stderr, /private-/);
    const { data } = JSON.parse(result.stdout);
    assert.deepEqual((data.items ?? data)[0].headers, [
      { Authorization: "[REDACTED]", authorization: "[REDACTED]" },
      { AUTHORIZATION: "[REDACTED]", note: "received Bearer [REDACTED]" },
    ]);
  }
});

test("NDJSON reports read backoff without retrying disabled strategies", async t => {
  const profile = { apiBasePath: "/client/v1/api", authMode: "device" };
  for (const [args, status, problemCode, exit, code, retryable] of [
    [["job", "wait", "J"], 429, "rate_limited", 10, "RATE_LIMITED", true],
    [["operation", "get", "test-operation"], 503, "backend_down", 11, "PLATFORM_UNAVAILABLE", true],
    [["search", "sample"], 503, "jev_not_configured", 11, "PLATFORM_UNAVAILABLE", false],
  ]) {
    const retryAfter = status === 429 ? "12" : "Wed, 21 Oct 2037 07:28:00 GMT";
    const { run, requests } = await mockSag(t, () => ({
      status, headers: { "Retry-After": retryAfter }, body: { error: { code: problemCode, message: "Rejected" } },
    }), { profile });
    const error = ndjson(await run(...args, "--output=ndjson"), args[0], exit);
    assert.equal(error.code, code);
    assert.equal(error.status, status);
    assert.equal(error.problemCode, problemCode);
    assert.equal(error.retryAfter, retryAfter);
    assert.equal(error.retryable, retryable);
    assert.equal(error.details.stage, args[0] === "job" ? "job_wait" : "response");
    assert.equal(requests.length, 1);
  }
});

for (const accepted of [false, true]) {
  test("NDJSON retains recovery information after losing the " + (accepted ? "job" : "write") + " response", async t => {
    const operationKey = "test-ndjson-ingest";
    const lost = { stream: res => res.destroy() };
    const { run, writes } = await mockAimLocal(t, ({ path }) => {
      if (path === detail + "/documents/ingest") return accepted
        ? { status: 201, body: { id: "D", source_id: source.id, job_id: "J", status: "pending" } } : lost;
      if (path === "/api/v1/jobs/J") return lost;
    });
    const result = await run("document", "ingest", "--source", source.id, "--text", "private-body",
      "--operation-key", operationKey, "--wait", "--output=ndjson");
    assert.doesNotMatch(result.stdout + result.stderr, /private-body|simulated\.local|mock-sag-only/);
    const error = ndjson(result, "document", 10);
    assert.equal(error.code, "NETWORK_UNREACHABLE");
    assert.equal(error.retryable, false);
    assert.match(error.hint, accepted ? /job get J/ : /operation get test-ndjson-ingest/);
    assert.deepEqual(error.details, {
      operationKey, sourceId: source.id,
      ...(accepted ? { accepted: true, jobId: "J", documentId: "D", stage: "job_wait",
        jobFinished: null, knowledgeAvailable: null } : { outcome: "unknown" }),
    });
    assert.equal(writes().length, 1);
  });
}

test("a static token uses the selected desktop port without probing the login mode", async t => {
  const preload = [
    "const endpoint = new URL(process.env.SAG_URL);",
    "process.env.SAG_DESKTOP_PORT = endpoint.port; delete process.env.SAG_URL;",
    "const send = globalThis.fetch;",
    "globalThis.fetch = (url, init) => {",
    "  if (new URL(url).origin !== endpoint.origin) throw new Error('wrong target');",
    "  return send(url, init);",
    "};",
  ].join("\n");
  const { run, requests } = await mockSag(t, (_, authenticated) =>
    authenticated ? { body: [] } : { status: 401 },
    { nodeArgs: ["--import", "data:text/javascript," + encodeURIComponent(preload)] });
  const result = await run("--json", "source", "list");
  assert.equal(result.code, 0, result.stdout);
  assert.deepEqual(JSON.parse(result.stdout), { schema: "aimkb.cli.v1", ok: true, data: [] });
  assert.deepEqual(requests.map(r => r.path), ["/api/v1/sources"]);
});
