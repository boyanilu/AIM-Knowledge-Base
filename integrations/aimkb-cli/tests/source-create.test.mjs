import assert from "node:assert/strict";
import test from "node:test";
import { mockAimLocal as setup, json, preflight, source, routes, detail } from "./support/aim-local.mjs";

const name = source.name;
const key = "test-source-013";
const otherKey = "test-source-013-b";
const create = ["source", "create", name, "--operation-key", key];

test("compiled aim-local create sends the plugin payload and yields an ID for source and document reads", async t => {
  const { run, writes, paths, journal } = await setup(t);
  const description = " 演练说明 ";
  const saved = json(await run("--profile", "aim-local", "source", "create", "  " + name + " ",
    "--description", description, "--connector", "file_upload", "--config", "{}", "--json"));
  assert.deepEqual(paths(), [...preflight, routes, routes, detail]);
  assert.deepEqual(writes(), [{ method: "POST", path: routes,
    body: { name, description, connector_kind: "file_upload", config: {} } }]);
  assert.equal(saved.outcome, "confirmed");
  assert.equal(saved.verified, true);
  assert.equal(saved.name, name);
  assert.equal(saved.description, description);
  assert.equal(saved.status, "active");
  assert.equal(saved.connector_kind, "file_upload");
  assert.equal(saved.id, source.id);
  assert.equal(saved.sourceId, saved.id);
  assert.equal(json(await run("source", "get", saved.id, "--json")).id, saved.id);
  assert.equal(json(await run("source", "list", "--json"))[0].id, saved.id);
  assert.deepEqual(json(await run("document", "list", "--source", saved.id, "--json")), []);
  assert.equal(paths().at(-1), detail + "/documents");
  assert.equal(writes().length, 1);
  assert.doesNotMatch(await journal(), /模拟验收库|演练说明|simulated\.local|private-response/);
});

test("same key and implicit replay read the original ID, including human and quiet output", async t => {
  const { run, writes, paths, rows } = await setup(t);
  const saved = json(await run(...create, "--json"));
  assert.deepEqual(writes()[0].body, { name, description: "", connector_kind: "file_upload", config: {} });
  rows[0].status = "paused";
  const replay = json(await run(...create, "--json"));
  assert.equal(replay.id, saved.id);
  assert.equal(replay.status, "paused");
  const human = await run("source", "create", name, "--description", "");
  assert.equal(human.code, 0);
  assert.match(human.stdout, /confirmed.*mock_source_013.*模拟验收库-13.*paused.*file_upload/s);
  assert.equal((await run(...create, "--quiet")).stdout.trim(), saved.id);
  assert.equal(paths().filter(path => path === routes).length, 2);
  assert.equal(paths().filter(path => path === detail).length, 4);
  const original = json(await run("operation", "get", key, "--json"));
  assert.equal(original.sourceId, saved.id);
  assert.equal(original.outcome, "confirmed");
  json(await run(...create, "--description", "different", "--json"), 50, "CONFIG_CONFLICT");
  assert.equal(writes().length, 1);
});

test("a pre-existing name conflicts before POST and is never treated as the new source", async t => {
  const { run, rows, writes, journal } = await setup(t);
  rows.push({ ...source, name: " " + name + " " }, { ...source, id: "other" });
  const error = json(await run(...create, "--json"), 50, "CONFIG_CONFLICT");
  assert.equal(error.details.submitted, false);
  assert.deepEqual(error.details.existingSourceIds, [source.id, "other"]);
  assert.match(error.hint, /source list/);
  assert.equal(writes().length, 0);
  await assert.rejects(journal(), { code: "ENOENT" });
  rows.length = 0;
  assert.equal(json(await run(...create, "--json")).id, source.id);
  json(await run("source", "create", name, "--operation-key", otherKey, "--json"), 50, "CONFIG_CONFLICT");
  assert.equal(writes().length, 1);
});

test("two concurrent creates of the same name with distinct keys and descriptions issue one POST", async t => {
  const { run, writes } = await setup(t);
  const results = await Promise.all([run(...create, "--json"), run("source", "create", name,
    "--operation-key", otherKey, "--description", "second", "--json")]);
  assert.deepEqual(results.map(r => r.code).sort(), [0, 50]);
  assert.equal(json(results.find(r => !r.code)).id, source.id);
  assert.equal(json(results.find(r => r.code), 50, "CONFIG_CONFLICT").details.submitted, false);
  assert.equal(writes().length, 1);
});

test("invalid parameters and other legacy writes fail before any network request", async t => {
  const { run, requests } = await setup(t);
  for (const args of [
    ["source", "create", " 　"], ["source", "create", "🧪".repeat(201)], [...create, "--connector", "web"],
    [...create, "--config", '{"urls":[]}'], [...create, "--config", "null"], [...create, "--config", "[]"],
    [...create, "--config", "{"], ["source", "create", name, "--operation-key", "short"],
    ["source", "update", "virtual", "--name", "new"], ["source", "sync", "virtual"],
    ["document", "reprocess", "virtual-doc", "--source", "   "],
  ]) json(await run(...args, "--json"), 2, "INVALID_ARGUMENT");
  assert.equal(requests.length, 0);
  const limit = "🧪".repeat(200);
  assert.equal(json(await run("source", "create", limit, "--json")).name, limit);
});

test("read denial during the name check never reserves the key or sends a write", async t => {
  const { run, writes, journal } = await setup(t, ({ path }) => path === routes &&
    { status: 403, body: { error: { message: "private-response" } } });
  const error = json(await run(...create, "--json"), 21, "PERMISSION_DENIED");
  assert.equal(error.details.submitted, false);
  assert.equal(writes().length, 0);
  await assert.rejects(journal(), { code: "ENOENT" });
});

for (const [status, code, exit, outcome] of [
  [403, "PERMISSION_DENIED", 21, "failed"],
  [409, "DOCUMENT_NOT_READY", 31, "unknown"],
]) {
  test("create HTTP " + status + " preserves the journal outcome without resubmitting", async t => {
    const { run, writes } = await setup(t, ({ method }) => method === "POST" &&
      { status, body: { error: { message: "private-response" } } });
    const error = json(await run(...create, "--json"), exit, code);
    assert.equal(error.details.outcome, outcome);
    assert.equal(error.details.operationKey, key);
    assert.match(error.hint, /operation get/);
    if (status === 409) assert.match(error.message, /conflict/);
    if (status === 403) assert.match(error.message, /permission/);
    if (outcome === "unknown") json(await run(...create, "--json"), 11, "SERVICE_NOT_READY");
    else json(await run(...create, "--json"), exit, code);
    assert.equal(writes().length, 1);
  });
}

test("accepted POST with a stalled body is unknown and all automatic retries remain blocked", async t => {
  const { run, writes } = await setup(t, ({ method }) => method === "POST" && { status: 201, stall: true }, 650);
  const error = json(await run(...create, "--json"), 10, "REQUEST_TIMEOUT");
  assert.match(error.message, /timed out/);
  assert.equal(error.details.outcome, "unknown");
  assert.match(error.hint, /source list/);
  for (const args of [create, ["source", "create", name, "--operation-key", otherKey]]) {
    json(await run(...args, "--json"), 11, "SERVICE_NOT_READY");
  }
  assert.equal(writes().length, 1);
});

test("verification failure preserves confirmed ID and a future replay can only read it", async t => {
  let reads = 0;
  const { run, writes } = await setup(t, ({ path }) => {
    if (path === detail && ++reads === 1) return { status: 403, body: { message: "private-response" } };
    if (path === detail && reads === 2) return { body: { ...source, id: "other" } };
  });
  for (const [exit, code] of [[21, "PERMISSION_DENIED"], [70, "INVALID_RESPONSE"]]) {
    const failure = json(await run(...create, "--json"), exit, code);
    assert.equal(failure.details.outcome, "confirmed");
    assert.equal(failure.details.sourceId, source.id);
    assert.equal(failure.details.verified, false);
    assert.match(failure.hint, /source get mock_source_013/);
  }
  assert.equal(json(await run(...create, "--json")).id, source.id);
  assert.equal(writes().length, 1);
});

test("a mismatched creation receipt never supplies a usable ID", async t => {
  const { run, writes, paths } = await setup(t, ({ method }) => method === "POST" &&
    { status: 201, body: { ...source, connector_kind: "web" } });
  const failure = json(await run(...create, "--json"), 70, "INVALID_RESPONSE");
  assert.equal(failure.details.outcome, "unknown");
  assert.equal(failure.details.sourceId, undefined);
  assert.equal(paths().includes(detail), false);
  assert.equal(writes().length, 1);
});
