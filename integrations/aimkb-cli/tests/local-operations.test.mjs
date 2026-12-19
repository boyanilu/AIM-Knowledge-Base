import assert from "node:assert/strict";
import { approveDelete } from "./support/local-write.mjs";
import { execFile } from "node:child_process";
import { existsSync } from "node:fs";
import { readFile, writeFile, unlink } from "node:fs/promises";
import { join } from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import test from "node:test";
import { cli } from "./support/entry.mjs";
import { promisify } from "node:util";
import { mockSag } from "./support/mock-sag.mjs";
import { fixture, text, document, source, token, profile, user, root, mode } from "./support/local-write.mjs";

const key = "example-action-011";
const options = { operationKey: key };
const job = { id: "J3", source_id: "S_1", document_id: "D-2" };
const doc = { id: "D-2", source_id: "S_1", job_id: "J3" };
const reprocess = { operation: "documents.reprocess", ...document };
const upload = { operation: "documents.upload", sourceId: "S_1",
  file: new File(["private-bytes"], "private-name.txt", { type: "text/plain" }) };
const sensitive = /private-|虚拟内容|样本|合成资料|synthetic\.local|user1|authorization|Bearer|confirmation_token/i;
const writes = client => client.calls.filter(([method]) => method !== "GET").length;
const journal = client => join(client.home, "local-operations.json");
const read = client => readFile(journal(client), "utf8");
const accepted = ({ method }) => method !== "GET" && Response.json(doc, { status: 201 });

for (const [input, status, receipt, locator] of [
  [source, 201, { id: "S_1" }, "source get S_1"],
  [text, 201, doc, "document status D-2 --source S_1"],
  [upload, 201, doc, "document status D-2 --source S_1"],
  [reprocess, 200, { ...job, status: "running", type: "process_document" }, "document status D-2 --source S_1"],
  [{ operation: "documents.delete", ...document }, 202,
    { ...job, status: "queued", type: "delete_document" }, "document list --source S_1"],
]) {
  test(input.operation + " reuses the same key after restart and returns safe resource checks", async () => {
    const first = await fixture({ respond: ({ method }) => method !== "GET" &&
      Response.json({ ...receipt, body: "private-response", token }, { status }) });
    const saved = await first.write(input, { ...options, approveDelete });
    assert.equal(saved.outcome, "confirmed");
    assert.equal(saved.operationKey, key);
    assert.equal(saved.httpStatus, status);
    assert.equal(saved.sourceId, "S_1");
    assert.ok(saved.checks[1].includes(locator));
    if (input !== source) {
      assert.equal(saved.jobId, "J3");
      assert.equal(saved.jobCheck, "GET /api/v1/jobs/J3");
      assert.equal(saved.documentId, "D-2");
    }
    const retry = await fixture({ home: first.home });
    const { sourceName, filename, cleanupStatus, deletionVerified, ...journalView } = saved;
    assert.deepEqual(await retry.inspect(key), journalView);
    const replay = input.operation === "documents.delete" ? { ...journalView, cleanupStatus, deletionVerified } : saved;
    assert.deepEqual(await retry.write(input, { ...options, approveDelete }), replay);
    assert.deepEqual(await retry.write(input, { approveDelete }), replay);
    assert.equal(writes(first), 1);
    assert.equal(writes(retry), 0);
    const raw = await read(first);
    assert.equal(JSON.parse(raw).entries.length, 1);
    assert.doesNotMatch(raw + JSON.stringify(saved), sensitive);
  });
}

test("same key binds target, action, body and authenticated user across re-login", async () => {
  const first = await fixture({ respond: accepted });
  await first.write(text, options);
  for (const other of [{ ...text, text: "changed" }, { ...text, title: "changed" },
    { ...text, sourceId: "S_2" }, source, upload, reprocess]) {
    await assert.rejects(first.write(other, options), { code: "CONFIG_CONFLICT", exitCode: 50 });
  }
  const stranger = await fixture({ home: first.home, respond: ({ path }) =>
    path.endsWith("/me") && Response.json({ ...user, id: "user2" }) });
  await assert.rejects(stranger.write(text, options), { code: "CONFIG_CONFLICT" });
  await assert.rejects(stranger.inspect(key), { code: "RESOURCE_NOT_FOUND" });
  assert.equal(writes(first), 1);
  assert.equal(writes(stranger), 0);
});

test("file content, name and type affect the digest, file timestamps do not", async () => {
  const client = await fixture({ respond: accepted });
  const result = await client.write(upload, options);
  const same = new File(["private-bytes"], upload.file.name, { type: upload.file.type, lastModified: 0 });
  assert.deepEqual(await client.write({ ...upload, file: same }, options), result);
  for (const file of [
    new File(["changed-bytes"], upload.file.name, { type: upload.file.type }),
    new File(["private-bytes"], "other.txt", { type: upload.file.type }),
    new File(["private-bytes"], upload.file.name, { type: "application/octet-stream" }),
  ]) await assert.rejects(client.write({ ...upload, file }, options), { code: "CONFIG_CONFLICT" });
  assert.equal(writes(client), 1);
});

test("generated key survives a retry with no key and a fresh explicit key allows intentional duplication", async () => {
  const client = await fixture({ respond: accepted });
  const first = await client.write(text);
  assert.ok(first.operationKey);
  assert.deepEqual(await client.write({ title: text.title, text: text.text, sourceId: "S_1", operation: text.operation }), first);
  assert.equal(writes(client), 1);
  assert.equal((await client.write(text, options)).operationKey, key);
  assert.equal(writes(client), 2);
});

test("cancelling after the journal claim but before fetch allows a safe retry", async t => {
  const client = await fixture({ respond: accepted });
  const cancel = new AbortController();
  const any = AbortSignal.any;
  t.mock.method(AbortSignal, "any", signals => {
    if (signals.includes(cancel.signal) && existsSync(journal(client))) cancel.abort(token);
    return any(signals);
  });
  await assert.rejects(client.write(text, { ...options, signal: cancel.signal }),
    { code: "REQUEST_CANCELLED", exitCode: 130 });
  assert.equal(writes(client), 0);
  assert.deepEqual(JSON.parse(await read(client)).entries, []);
  assert.equal((await client.write(text, options)).outcome, "confirmed");
  assert.equal(writes(client), 1);
});

for (const [name, status, code, outcome] of [
  ["unauthorized", 401, "AUTH_REQUIRED", "failed"],
  ["expired_token", 401, "AUTH_EXPIRED", "failed"],
  ["denied", 403, "PERMISSION_DENIED", "failed"],
  ["invalid input", 422, "INVALID_ARGUMENT", "failed"],
  ["lease conflict", 409, "DOCUMENT_NOT_READY", "unknown"],
  ["server error", 503, "SERVICE_NOT_READY", "unknown"],
  ["gateway timeout", 408, "INVALID_RESPONSE", "unknown"],
  ["connection dropped after receipt", 0, "NETWORK_UNREACHABLE", "unknown"],
  ["response timeout", -1, "REQUEST_TIMEOUT", "unknown"],
  ["client cancellation", -2, "REQUEST_CANCELLED", "unknown"],
  ["incompatible success", 201, "INVALID_RESPONSE", "unknown"],
]) {
  test(name + " remains " + outcome + " without submitting again", async () => {
    const cancel = new AbortController();
    const first = await fixture({
      override: { timeouts: { connectionMs: status === -1 ? 20 : 5000 } },
      async respond({ method, signal }) {
        if (method === "GET") return;
        if (status === 0) throw new TypeError("private-network-failure");
        if (status === -1) return delay(1000, null, { signal });
        if (status === -2) { cancel.abort(); throw new Error("aborted"); }
        if (status === 401) return Response.json({ error: { code: name, message: token } }, { status });
        return Response.json({ message: "private-error", confirmation_token: token }, { status });
      },
    });
    await assert.rejects(first.write(text, { ...options, signal: cancel.signal }), error => {
      assert.equal(error.code, code);
      if (status === 401) assert.equal(error.exitCode, 20);
      assert.equal(error.metadata.details.outcome, outcome);
      assert.equal(error.metadata.details.operationKey, key);
      assert.match(error.hint, /operation get example-action-011/);
      assert.doesNotMatch(JSON.stringify(error.toShape()), sensitive);
      return true;
    });
    const client = await fixture({ home: first.home });
    const view = await client.inspect(key);
    assert.equal(view.outcome, outcome);
    assert.ok(view.checks[1].includes("document list --source S_1"));
    assert.equal(view.documentId, undefined);
    for (const input of [options, {}, ...(outcome === "unknown" ? [{ operationKey: "different-key" }] : [])]) {
      await assert.rejects(client.write(text, input), error => {
        assert.equal(error.metadata.details.outcome, outcome);
        if (outcome === "failed") assert.equal(error.code, code);
        if (status === 401) assert.equal(error.exitCode, 20);
        return true;
      });
    }
    assert.equal(writes(first), 1);
    assert.equal(writes(client), 0);
    assert.doesNotMatch((await read(first)) + JSON.stringify(view), sensitive);
  });
}

test("no journal or claim is made when identity cannot be established", async () => {
  const client = await fixture({ respond: ({ path }) => path.endsWith("/me") && new Response(null, { status: 401 }) });
  await assert.rejects(client.write(text, options), { code: "AUTH_REQUIRED" });
  await assert.rejects(client.inspect(key), { code: "AUTH_REQUIRED" });
  await assert.rejects(read(client), { code: "ENOENT" });
  assert.equal(writes(client), 0);
});

test("a receipt remains available to the caller if the local journal fails after acceptance", async () => {
  const client = await fixture({ async respond({ method }) {
    if (method !== "POST") return;
    const initial = JSON.parse(await read(client));
    assert.equal(initial.entries[0].result.outcome, "unknown");
    await writeFile(journal(client), "{");
    return Response.json(doc, { status: 201 });
  } });
  await assert.rejects(client.write(text, options), error => {
    assert.equal(error.code, "CONFIG_CONFLICT");
    assert.equal(error.metadata.details.journalUpdated, false);
    assert.equal(error.metadata.details.outcome, "confirmed");
    assert.equal(error.metadata.details.jobId, "J3");
    assert.match(error.hint, /document status D-2/);
    return true;
  });
  await assert.rejects(client.write(text, options), { code: "CONFIG_CONFLICT" });
  assert.equal(writes(client), 1);
});

test("invalid or secret keys and corrupt journals fail closed", async () => {
  const client = await fixture();
  for (const operationKey of ["", "short", "key with spaces", "x".repeat(201), token]) {
    await assert.rejects(client.write(reprocess, { operationKey }), { code: "INVALID_ARGUMENT" });
  }
  assert.deepEqual(client.calls, []);
  await assert.rejects(client.inspect(key), { code: "RESOURCE_NOT_FOUND" });
  await writeFile(journal(client), "{");
  await assert.rejects(client.write(text, options), { code: "CONFIG_CONFLICT" });
  await assert.rejects(client.inspect(key), { code: "CONFIG_CONFLICT" });
  assert.equal(await read(client), "{");
  assert.equal(writes(client), 0);
});

test("compiled operation get explains unsupported profiles without trying a server lookup", async t => {
  const { run, requests } = await mockSag(t, () => ({ status: 500 }));
  const response = await run("operation", "get", key, "--json");
  const error = JSON.parse(response.stdout).error;
  assert.equal(response.code, 2);
  assert.equal(error.code, "INVALID_ARGUMENT");
  assert.match(error.hint, /No server operation lookup/);
  assert.deepEqual(requests, []);
});

// Inject only in this child: fake keychain module and a closed set of mock GETs.
// No OS keychain access, live fetch or mutation command is needed.
test("compiled operation get reads a verified local receipt in JSON and human mode", async () => {
  const client = await fixture({ respond: accepted });
  const saved = await client.write(text, options);
  const config = join(client.home, "config.yaml");
  const keyring = "data:text/javascript," + encodeURIComponent(
    "export class Entry { getPassword() { return " + JSON.stringify(token) + "; } }");
  const loader = "data:text/javascript," + encodeURIComponent(
    "export async function resolve(s,c,n) { return s === '@napi-rs/keyring' ? {shortCircuit:true,url:" +
    JSON.stringify(keyring) + "} : n(s,c); }");
  const routes = { "/": root, "/api/v1/auth/status": mode, "/api/v1/auth/me": user };
  const preload = "data:text/javascript," + encodeURIComponent(
    "import { register } from 'node:module'; register(" + JSON.stringify(loader) + ");" +
    "const routes=" + JSON.stringify(routes) + ";" +
    "globalThis.fetch=async (url,init)=>{const path=new URL(url).pathname;" +
    "if(init.method!=='GET'||!Object.hasOwn(routes,path))process.exit(99);return Response.json(routes[path]);};");
  const env = { HOME: client.home, USERPROFILE: client.home, PATH: client.home, SAG_CLI_CONFIG: config };
  if (process.versions.electron) env.ELECTRON_RUN_AS_NODE = "1";
  if (process.platform === "win32") env.SystemRoot = process.env.SystemRoot;
  const run = (...args) => promisify(execFile)(process.execPath, [
    "--import", preload, cli, "--profile", "aim-local", "operation", "get", key, ...args,
  ], { cwd: client.home, env, windowsHide: true, timeout: 15000 });
  await writeFile(config, JSON.stringify({ version: 2, currentProfile: "aim-local", profiles: { "aim-local": profile } }));
  try {
    const response = JSON.parse((await run("--json")).stdout);
    assert.equal(response.schema, "aimkb.cli.v1");
    assert.deepEqual(response.data, saved);
    const human = (await run()).stdout;
    assert.match(human, /confirmed/);
    assert.match(human, /document status D-2 --source S_1/);
    assert.doesNotMatch(human, sensitive);
  } finally {
    await unlink(config);
  }
});
