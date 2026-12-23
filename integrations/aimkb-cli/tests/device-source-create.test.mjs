import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import { mockDevice, api, client, expires, identity } from "./support/device.mjs";

const key = "synthetic-device-source-key";
// The file-only restriction for local writes must not change the SDK's device connector options.
const input = {
  name: "Synthetic device source", description: "Mock description",
  connector_kind: "web", config: { urls: ["https://synthetic.invalid/sample"] },
};
const source = {
  id: "synthetic-source-id", operation_id: "test-create", name: input.name, description: input.description,
  source_type: "web", connector_kind: input.connector_kind, status: "active",
  document_count: 0, chunk_count: 0, event_count: 0, created_at: expires, updated_at: expires,
};
const sensitive = /synthetic\.invalid|mock-sag-only|synthetic-session|authorization:|bearer /i;

test("device source create keeps SDK options and JSON, then recovers by operation key without a second POST", async t => {
  const writes = [];
  const lookup = client + "/operations/" + key;
  const mock = await mockDevice(t, ({ method, path, body, operationKey }) => {
    if (path === lookup) return { body: {
      operation_id: source.operation_id, status: "completed", http_status: 201, response: source,
    } };
    if (method === "POST" && path === api + "/sources") {
      writes.push({ key: operationKey, body });
      return { status: 201, body: source };
    }
    return { status: 404 };
  });
  const { home, calls } = mock;

  for (let attempt = 0; attempt < 2; attempt++) {
    const result = await mock.run("source", "create", input.name, "--description", input.description,
      "--connector", input.connector_kind, "--config", JSON.stringify(input.config), "--operation-key", key, "--json");
    assert.doesNotMatch(result.stdout + result.stderr, sensitive);
    const output = JSON.parse(result.stdout);
    assert.equal(result.code, 0, output.error?.message);
    assert.equal(output.schema, "aimkb.cli.v1");
    assert.equal(output.ok, true);
    assert.deepEqual(output.data, { ...source, operationKey: key });
  }
  assert.deepEqual(calls, [...identity, ["POST", api + "/sources", true], ...identity, ["GET", lookup, true]]);
  assert.deepEqual(writes, [{ key, body: input }]);
  const raw = await readFile(join(home, "personal-operations.json"), "utf8");
  assert.doesNotMatch(raw, sensitive);
  assert.ok(!raw.includes(input.name) && !raw.includes(input.description));
  const { entries } = JSON.parse(raw);
  assert.equal(entries.length, 1);
  assert.equal(entries[0].operation, "source.create");
  assert.equal(entries[0].key, key);
  assert.equal(entries[0].completed, true);
});
