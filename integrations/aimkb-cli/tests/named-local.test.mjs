import assert from "node:assert/strict";
import { rm, writeFile } from "node:fs/promises";
import { join } from "node:path";
import test from "node:test";
import { detail, json, mockNamedLocal, preflight, routes, source } from "./support/aim-local.mjs";

const docs = detail + "/documents";
const doc = {
  id: "doc_named", source_id: source.id, status: "ready", progress: 100, has_publication: true,
  filename: "named.txt", content_type: "text/plain", size_bytes: 4, chunk_count: 1, event_count: 1,
  token_usage: 0, error: null, created_at: source.created_at, updated_at: source.updated_at,
};
const target = docs + "/" + doc.id;
const job = {
  source_id: source.id, document_id: doc.id, status: "queued", progress: 0, attempts: 0,
  error: null, created_at: source.created_at, started_at: null, finished_at: null,
};

function respond({ method, path }) {
  if (method === "GET" && path === "/api/v1/system/capabilities")
    return { body: { max_upload_mb: 2, allowed_upload_exts: [".txt"] } };
  if (method === "POST" && path === docs) return { status: 201, body: doc };
  if (method === "POST" && path === docs + "/ingest")
    return { status: 201, body: { ...doc, id: "doc_text", filename: "text.md" } };
  if (method === "GET" && path === docs) return { body: [doc] };
  if (method === "GET" && path === target) return { body: doc };
  if (method === "POST" && path === target + "/reprocess")
    return { body: { ...job, id: "process_named", type: "process_document" } };
  if (method === "DELETE" && path === target)
    return { status: 202, body: { ...job, id: "cleanup_named", type: "delete_document" } };
}

// No default profile, ambient agent login or real keychain in either subprocess environment.
for (const options of [
  { profileName: "office_PC" },
  { profileName: "lab-2", viaEnvironment: true,
    credentialRef: "sag-cli/lab-2/4f309e70-5504-46d6-83fa-350b6e1ce5aa" },
]) {
  const selector = options.viaEnvironment ? "SAG_PROFILE" : "--profile";
  test(selector + " selects the named SAG credential for all five writes and journal checks", async t => {
    let file;
    t.after(async () => { if (file) await rm(file, { force: true }); });
    const { run, home, writes, paths } = await mockNamedLocal(t, options, respond);
    file = join(home, doc.filename);
    await writeFile(file, "test");
    const prefix = options.viaEnvironment ? [] : ["--profile", options.profileName];
    const invoke = (...args) => run(...prefix, ...args, "--json");
    const scope = ["--source", source.id];
    const remove = ["document", "delete", doc.id, ...scope];
    const receipts = [
      json(await invoke("source", "create", source.name)),
      json(await invoke("document", "upload", file, ...scope)),
      json(await invoke("document", "ingest", "--text", "test", ...scope)),
      json(await invoke("document", "reprocess", doc.id, ...scope)),
    ];
    const before = paths();
    json(await invoke(...remove), 2, "INVALID_ARGUMENT");
    assert.deepEqual(paths(), before);
    const deleted = json(await invoke(...remove, "--yes"));
    receipts.push(deleted);
    assert.equal(deleted.filename, doc.filename);
    assert.equal(deleted.sourceName, source.name);
    const command = "aimkb --profile " + options.profileName + " ";
    for (const receipt of receipts) {
      assert.equal(receipt.outcome, "confirmed");
      assert.equal(receipt.sourceId, source.id);
      assert.equal(receipt.checks[0], command + "operation get " + receipt.operationKey + " --json");
      assert.ok(receipt.checks.every(check => check.startsWith(command)));
    }
    const saved = json(await invoke("operation", "get", deleted.operationKey));
    assert.equal(saved.jobId, "cleanup_named");
    assert.deepEqual(saved.checks, deleted.checks);
    assert.equal(paths().filter(path => path === preflight[2]).length, 6);
    assert.deepEqual(writes().map(({ method, path }) => [method, path]), [
      ["POST", routes], ["POST", docs], ["POST", docs + "/ingest"],
      ["POST", target + "/reprocess"], ["DELETE", target],
    ]);
  });
}

for (const serverMode of ["password", "unknown"]) {
  test("named local profile stops before sharing credentials or changing login mode: " + serverMode, async t => {
    const profileName = "office_PC";
    const { run, paths, journal } = await mockNamedLocal(t, { profileName, serverMode });
    for (const command of [["auth", "login", "--name", "Test"], ["source", "create", source.name]]) {
      const start = paths().length;
      const error = json(await run("--profile", profileName, ...command, "--json"), 50, "CONFIG_CONFLICT");
      assert.deepEqual(paths().slice(start), preflight.slice(0, 2));
      if (serverMode === "password") assert.match(error.message, /--auth-mode device/);
    }
    await assert.rejects(journal(), { code: "ENOENT" });
  });
}
