import assert from "node:assert/strict";
import { mkdir, mkdtemp, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";
import { info, session } from "./support/device.mjs";
import { mockSag } from "./support/mock-sag.mjs";

const api = "/api/v1";
const client = "/client/v1";
const search = "/manufacturing/pcd/search";
const hit = {
  source_id: "test_a", source_name: "Trial", index_id: "idx", document_id: "doc", filename: "trial.pdf",
  code: "PCD-X-07", revision: "A", revision_state: "unknown", simulated: true, method: "text",
  outside_range: false, fastener: "FX", device: "007", drawings: [], references: {},
  layers: [{ side: "entry", material: "M1", thickness_mm: "1.8" },
    { side: "exit", material: "M2", thickness_mm: "1.6" }],
  total_mm: "3.4", page: 1, row_no: 4, raw: "trial text", bbox: null,
};
const { outside_range, layers, total_mm, row_no, raw, bbox, ...file } = hit;
const documentHit = { ...file, rows: [{ outside_range, layers, total_mm, row_no, raw, bbox }] };

async function fixture(t, mode = "local") {
  const dir = await mkdtemp(join(tmpdir(), "aimkb-editions-"));
  t.after(() => rm(dir, { recursive: true, force: true, maxRetries: 3 }));
  const state = { edition: "b", features: ["pcd"], status: 200 };
  let starts = 0;
  const user = { id: "one", name: "Alice", email: "", created_at: "2026-01-01T00:00:00Z" };
  const { run, requests, origin, env } = await mockSag(t, ({ path, method, body }, signed) => {
    if (!signed) {
      if (path === api + "/system/capabilities") return { body: {
        search_strategy: "multi_jev", search_strategies: ["vector", "multi_jev"],
        search_strategies_disabled: { multi_jev: { reason: "jev_not_configured" } },
      } };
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
    if (path === api + "/sources" && method === "GET") return { body: [] };
    if (path === api + "/sources" || path === api + "/sources/trial") return {
      status: method === "POST" ? 201 : 200, body: {
        id: "trial", name: "Sample", source_type: "document", connector_kind: "file_upload", status: "active",
        description: "", document_count: 0, chunk_count: 0, event_count: 0, created_at: user.created_at, updated_at: user.created_at,
      },
    };
    if (method === "POST" && path === (mode === "local" ? api : client + "/api") + search) {
      if (state.status === 409) return { status: 409, body: {
        error: { code: state.problemCode, message: "private-message" },
      } };
      return { status: state.status, body: {
        indexed_documents: 1, incomplete_documents: 0, issues: [], document_count: 1, row_count: 1,
        group_by: body.group_by ?? "document", result_count: 1, next_offset: null,
        hits: [body.group_by === "row" ? hit : body.group_by === "total_mm"
          ? { ...file, outside_range, row_no, raw, bbox, value: total_mm, document_count: 1, row_count: 1 }
          : documentHit],
      } };
    }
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
    state.features = id === "b" ? ["pcd"] : id === "default" ? ["jev"] : [];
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

test("search help and the CLI capability inventory follow the selected retrieval features", async t => {
  const { json, select, run } = await fixture(t);
  for (const id of ["a", "b", "default"]) {
    await select(id);
    const help = (await run("search", "--help")).stdout;
    assert.match(help, /multi_es_fast/u);
    assert.equal(help.includes("multi_jev"), id === "default");
    await json(["auth", "login", "--name", "Alice"]);
    const report = await json(["capabilities"]);
    assert.equal(report.cli.searchStrategies.includes("multi_jev"), id === "default");
    assert.deepEqual(report.server.searchStrategies, id === "default" ? ["vector", "multi_jev"] : ["vector"]);
    assert.equal(/jev/iu.test(JSON.stringify(report)), id === "default");
    if (id !== "default") await json(["search", "test", "--strategy", "multi_jev"], "INVALID_ARGUMENT");
  }
});

test("edition login belongs to its library even on a reused port, and PCD requires both declarations", async t => {
  const { json, select, run, requests, state, env } = await fixture(t);
  const login = ["auth", "login", "--name", "Alice"];
  const query = ["pcd", "search", "PCD-X-07"];
  await json(query, "INVALID_ARGUMENT");
  for (const id of ["default", "a"]) {
    await select(id);
    assert.doesNotMatch((await run("--help")).stdout, /pcd/iu);
    await json(query, "INVALID_ARGUMENT");
    assert.deepEqual(requests, []);
  }
  await json(login);
  await select("b");
  assert.match((await run("--help")).stdout, /Test b[\s\S]+pcd/u);
  assert.doesNotMatch((await run("auth", "login", "--help")).stdout, /--web-url/u);
  const identity = await json(["auth", "status"]);
  assert.deepEqual([identity.edition, identity.product, identity.authenticated], ["b", "Test b", false]);
  assert.match(identity.hint, /edition b.*--api-port.*--web-port.*--data-home.*auth login --name/u);
  const doctor = await json(["doctor"]);
  assert.equal(doctor.checks.find(check => check.name === "authentication").hint, identity.hint);
  await json(["auth", "login"], "AUTH_REQUIRED");
  await json(query, "AUTH_REQUIRED");
  await json(login);
  const receipt = await json(["source", "create", "Sample"]);
  assert.match(receipt.checks[0], /edition b.*--api-port.*--web-port.*--data-home.*operation get/u);
  assert.ok(!receipt.checks[0].includes(env.SAG_DSH_CONNECTION_FILE));
  await json(["--url", env.SAG_CLIENT_PUBLIC_URL, ...query], "CONFIG_CONFLICT");
  assert.deepEqual(requests, []);
  state.features = [];
  await json(query, "CONFIG_CONFLICT");
  assert.deepEqual(requests.map(r => r.path), [api + "/system/health"]);
  await select("b", "sandbox");
  await json(query, "AUTH_REQUIRED");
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

test("PCD keeps explicit scope, exact numbers and ordered thicknesses, with no fallback on failure", async t => {
  const { select, json, requests, state, run } = await fixture(t);
  await select("b");
  await json(["auth", "login", "--name", "Alice"]);
  const query = ["pcd", "search", "PCD-X-07", "--device", "007", "--layer-count", "2",
    "--entry", "M1", "--entry-mm", "1.80", "--exit", "M2", "--exit-mm", "1.6"];
  await json(["pcd", "search", hit.code, "--identifier", hit.code], "INVALID_ARGUMENT");
  assert.deepEqual(requests, []);
  for (const [number, flag] of [[hit.code, "--identifier"], ["R-020-L01", "--device"], ["CPS2003", "--ref"]]) {
    const result = await run("--json", "pcd", "search", "--source", "test_a", number);
    const { error } = JSON.parse(result.stdout);
    assert.equal(error.code, "INVALID_ARGUMENT");
    assert.ok(error.message.includes(flag));
    assert.match(error.message, /--source-id/u);
    assert.deepEqual(requests, []);
  }
  const multi = await run("--json", "pcd", "search", "--source", "test_a", "test_b");
  assert.equal(JSON.parse(multi.stdout).ok, true);
  assert.match(multi.stderr, /--source.*--identifier.*--device.*--ref/u);
  assert.deepEqual(requests.at(-1).body, { source_ids: ["test_a", "test_b"] });
  const ids = ["test_a", hit.code, "R-020-L01", "CPS2003"];
  await json(["pcd", "search", ...ids.flatMap(id => ["--source-id", id])]);
  assert.deepEqual(requests.at(-1).body, { source_ids: ids });
  await json(["pcd", "search", "--source", "test_a", "--device", "R-020-L01", "--ref", "CPS2003"]);
  assert.deepEqual(requests.at(-1).body, { source_ids: ["test_a"], device: "R-020-L01", ref: "CPS2003" });
  for (const option of ["--", "--identifier"]) {
    await json(["pcd", "search", "--source", "test_a", "test_b", option, hit.code]);
    assert.deepEqual(requests.at(-1).body, { source_ids: ["test_a", "test_b"], identifier: hit.code });
  }
  for (const flag of [["--source", ""], ["--source", "test_a", " "], ["--page-size", "101"]]) {
    await json([...query, ...flag], "INVALID_ARGUMENT");
    assert.deepEqual(requests, []);
  }
  assert.deepEqual((await json([...query, "--source", "test_a"])).hits, [documentHit]);
  assert.deepEqual(requests.at(-1), { method: "POST", path: api + search, body: {
    source_ids: ["test_a"], identifier: hit.code, device: "007", layer_count: 2,
    entry: "M1", entry_mm: "1.80", exit: "M2", exit_mm: "1.6",
  } });
  assert.doesNotMatch((await run(...query)).stdout, /M1 1.8 mm/u);
  assert.match((await run(...query, "--group-by", "row")).stdout, /PCD-X-07.*row 4.*simulated[\s\S]*M1 1.8 mm → M2 1.6 mm/u);
  assert.match((await run(...query, "--group-by", "total_mm")).stdout, /3.4 mm.*PCD-X-07.*row 4/u);
  const record = JSON.parse((await run("--output", "ndjson", ...query)).stdout);
  assert.deepEqual([record.operation, record.event, record.data.row_count], ["pcd", "completed", 1]);
  await json([...query, "--source", "other"], "INVALID_RESPONSE");
  state.status = 409;
  for (const [code, guidance] of [
    ["pcd_index_review_required", /rebuild/iu], ["pcd_publication_changed", /rerun/iu], [undefined, /conflict/iu],
  ]) {
    state.problemCode = code;
    requests.length = 0;
    const result = await run("--json", ...query);
    assert.equal(result.code, 31);
    const { error } = JSON.parse(result.stdout);
    assert.deepEqual([error.code, error.status, error.problemCode], ["DOCUMENT_NOT_READY", 409, code]);
    assert.match(error.message, guidance);
    assert.doesNotMatch(result.stdout, /private-message/u);
    assert.equal(requests.filter(r => r.path === api + search).length, 1);
  }
  state.status = 401;
  await json(query, "AUTH_REQUIRED");
  assert.deepEqual(requests.filter(r => r.method === "POST").map(r => r.path), [api + search]);
});

test("a password edition uses its own approval page and only the client-v1 search route", async t => {
  const { select, json, requests, env } = await fixture(t, "password");
  await select("b");
  const identity = await json(["auth", "status"]);
  assert.match(identity.hint, /edition b.*--data-home.*auth login and approve/u);
  env.SAG_CLIENT_WEB_URL = "http://127.0.0.1:1";
  await json(["auth", "login", "--no-browser"], "CONFIG_CONFLICT");
  assert.equal(requests.some(r => r.path === client + "/token"), false);
  env.SAG_CLIENT_WEB_URL = env.SAG_CLIENT_PUBLIC_URL;
  await json(["auth", "login", "--no-browser"]);
  await json(["pcd", "search", "--device", "007"], "INVALID_ARGUMENT");
  assert.equal(requests.some(r => r.method === "POST"), false);
  assert.equal((await json(["pcd", "search", "--device", "007", "--source", "test_a"])).row_count, 1);
  assert.deepEqual(requests.filter(r => r.method === "POST").map(r => r.path), [client + "/api" + search]);
});
