import assert from "node:assert/strict";
import { approveDelete, deleteReads } from "./support/local-write.mjs";
import { setTimeout as delay } from "node:timers/promises";
import test from "node:test";
import {
  fixture, token, profile, origin, api, source, document, text, preflight, createCall, root, mode, user,
} from "./support/local-write.mjs";

async function rejects(promise, code, exitCode, status) {
  await assert.rejects(promise, error => {
    assert.equal(error.code, code);
    assert.equal(error.exitCode, exitCode);
    const shape = error.toShape();
    if (status) assert.equal(shape.status, status);
    assert.doesNotMatch(JSON.stringify(shape), /synthetic|Bearer|confirmation_token|authorization|secret/i);
    return true;
  });
}

const creation = [...preflight, ["GET", api + "/sources", true], createCall];

test("a named local login verifies the SAG user before saving any session", async () => {
  const entry = await fixture({
    profileName: "office", credential: null,
    override: { credentialRef: "sag-cli/office/ce97378d-1ae2-4ddb-a276-e38cdd0f5493" },
  });
  assert.deepEqual(await entry.login(user.name), { accessToken: token, user });
  assert.deepEqual(entry.calls, [...preflight.slice(0, 2), ["POST", api + "/auth/login", false], preflight[2]]);
  assert.deepEqual(entry.bodies[2], { name: user.name });
  for (const change of [{ id: "another" }, { name: "another" }]) {
    const mismatch = await fixture({
      respond: r => r.path.endsWith("/me") && Response.json({ ...user, ...change }),
    });
    await rejects(mismatch.login(user.name), "INVALID_RESPONSE", 70);
  }
});

test("a password deployment requires device approval without trying a name or sending a saved token", async () => {
  const entry = await fixture({
    respond: r => r.path.endsWith("/status") && Response.json({ ...mode, mode: "password" }),
  });
  await assert.rejects(entry.login(user.name), { code: "CONFIG_CONFLICT", message: /--auth-mode device/ });
  assert.deepEqual(entry.calls, preflight.slice(0, 2));
});

test("another profile cannot read a receipt or reuse its key even with the same SAG user", async () => {
  const operationKey = "profile-replay-01";
  const first = await fixture({ profileName: "work-1" });
  await first.write(source, { operationKey });
  const second = await fixture({ home: first.home, profileName: "work-2" });
  await assert.rejects(second.inspect(operationKey), { code: "RESOURCE_NOT_FOUND" });
  await rejects(second.write(source, { operationKey }), "CONFIG_CONFLICT", 50);
  assert.deepEqual(second.calls, [...preflight, ...preflight]);
});

test("local writes use the selected loopback port and the user actually verified by SAG", async () => {
  for (const url of ["http://127.0.0.1:8001", "http://localhost:9080", "http://[::1]:9123"]) {
    const { write, calls } = await fixture({
      override: { url }, credential: "opaque-user-session",
      respond: r => r.path === "/" ? Response.json({ name: "SAG" })
        : r.path.endsWith("/status") ? Response.json({ mode: "local" })
        : r.path.endsWith("/me") && Response.json({ id: "account@example.test" }),
    });
    assert.equal((await write(source)).outcome, "confirmed");
    assert.deepEqual(calls, creation);
  }
});

test("optional metadata and release numbers do not prevent recovery across compatible upgrades", async () => {
  const key = "version-upgrade-01";
  const original = await fixture();
  const saved = await original.write(source, { operationKey: key });
  assert.deepEqual(original.calls, creation);
  for (const version of ["1.9.2", "0.0.3", "0.0.4", "next-preview", undefined]) {
    const retry = await fixture({
      home: original.home,
      respond: r => r.path === "/" ? Response.json({ ...root, version, docs: "/reference" })
        : r.path.endsWith("/status") && Response.json({ mode: "local", registration_open: true }),
    });
    assert.deepEqual(await retry.inspect(key), saved);
    assert.deepEqual(await retry.write(source, { operationKey: key }), saved);
    assert.deepEqual(retry.calls, [...preflight, ...preflight]);
  }
});

test("trusted keychain user is checked on every call, credentials only reach me and source routes", async () => {
  const { write, calls, bodies, reads } = await fixture({ options: { profile: "aim-local" } });
  const saved = await write(source);
  assert.deepEqual([saved.operation, saved.httpStatus, saved.id, saved.outcome], ["sources.create", 201, "S_1", "confirmed"]);
  assert.doesNotMatch(JSON.stringify(saved), /secret|synthetic/);
  assert.deepEqual(bodies[4], { name: source.name, description: "", connector_kind: "file_upload", config: {} });
  await write({ ...source, name: "另一合成资料库", description: "描述" });
  assert.deepEqual(calls, [...creation, ...creation]);
  assert.deepEqual(reads, [profile.credentialRef]);
});

const file = new File(["virtual"], "虚拟.txt", { type: "text/plain" });
const docs = api + "/sources/S_1/documents";
for (const [request, method, path, status, expectedBody] of [
  [{ operation: "documents.upload", sourceId: "S_1", file }, "POST", docs, 201, file],
  [text, "POST", docs + "/ingest", 201, { text: text.text, title: text.title }],
  [{ operation: "documents.reprocess", ...document }, "POST", docs + "/D-2/reprocess", 200, undefined],
  [{ operation: "documents.delete", ...document }, "DELETE", docs + "/D-2", 202, undefined],
]) {
  test(request.operation + " only uses its fixed method, path and payload", async () => {
    const result = status === 201
      ? { id: "D-2", source_id: "S_1", job_id: "J3" }
      : { id: "J3", document_id: "D-2", source_id: "S_1",
        type: status === 200 ? "process_document" : "delete_document", status: "queued" };
    const { write, calls, bodies } = await fixture({
      respond: r => r.method !== "GET" && Response.json({ ...result, access_token: token }, { status }),
    });
    const saved = await write(request, { approveDelete });
    for (const [field, expected] of Object.entries({ operation: request.operation, httpStatus: status, ...result, outcome: "confirmed" })) {
      assert.equal(saved[field], expected);
    }
    assert.doesNotMatch(JSON.stringify(saved), /access_token|synthetic/);
    const limits = expectedBody === file ? [["GET", api + "/system/capabilities", false]]
      : status === 200 ? [["GET", docs + "/D-2", true]] : status === 202 ? deleteReads : [];
    assert.deepEqual(calls, [...preflight, ...limits, [method, path, true]]);
    if (expectedBody === file) {
      const form = bodies.at(-1);
      assert.deepEqual([...form.keys()], ["file"]);
      assert.equal(form.get("file").name, file.name);
      assert.equal(await form.get("file").text(), "virtual");
    } else assert.deepEqual(bodies.at(-1), expectedBody);
  });
}

test("only a completed metadata-only deletion may return a null document ID", async () => {
  const job = { id: "J3", source_id: "S_1", document_id: null, type: "delete_document", status: "succeeded" };
  const changes = [{}, { source_id: "other" }, { document_id: "wrong" }, { document_id: undefined },
    { type: "process_document" }, { status: "queued" }];
  for (const change of changes) {
    const { write, calls } = await fixture({
      respond: r => r.method === "DELETE" && Response.json({ ...job, ...change }, { status: 202 }),
    });
    const pending = write({ operation: "documents.delete", ...document }, { approveDelete });
    if (Object.keys(change).length) await rejects(pending, "INVALID_RESPONSE", 70);
    else assert.equal((await pending).document_id, null);
    assert.deepEqual(calls, [...preflight, ...deleteReads, ["DELETE", docs + "/D-2", true],
      ...(Object.keys(change).length ? [] : [["GET", docs, true]])]);
  }
});

test("unknown operations, route injection, implicit targets and arbitrary connector settings never leave the CLI", async () => {
  const { write, calls } = await fixture();
  for (const input of [
    { operation: "sources.delete", sourceId: "S_1" }, { operation: "sources.sync", sourceId: "S_1" },
    { operation: "documents.pause", ...document }, { ...source, connector_kind: "web" },
    { ...source, method: "DELETE" }, { ...source, headers: {} }, { ...source, path: "/system/dsh-connection" },
    { ...text, sourceId: undefined }, { ...text, sourceId: " " }, { ...text, sourceId: ".." },
    { ...text, sourceId: "A/../B" }, { ...text, sourceId: "A%2FB" }, { ...text, sourceId: "A?x=1" },
    { operation: "documents.delete", ...document, documentId: "a#b" },
    { operation: "documents.reprocess", ...document, confirmationToken: "not-issued-".repeat(4) },
    { operation: "documents.delete", sourceId: "S_1" },
  ]) await rejects(write(input, { approveDelete: assert.fail }), "INVALID_ARGUMENT", 2);
  assert.deepEqual(calls, []);
});

test("no keychain user or a connector credential cannot trigger a request", async () => {
  for (const credential of [null, "", "sag_local_synthetic", "sag_local_a.b.c", "invalid session"]) {
    const calls = [];
    const context = fixture({ credential, respond: request => { calls.push(request); } });
    await rejects(context.then(({ write }) => write(source)), "AUTH_REQUIRED", 20);
    assert.deepEqual(calls, []);
  }
});

test("remote, direct URL, mismatched prefix, alternate credential and device reject before I/O", async () => {
  await rejects(fixture({ override: { credentialRef: "sag-cli/other" } }), "CONFIG_CONFLICT", 50);
  for (const change of [
    { override: { url: "https://example.invalid" } }, { override: { url: "http://localhost.example.invalid:8000" } },
    { options: { url: origin, profile: "aim-local" } }, { environment: { SAG_URL: origin, SAG_TOKEN: token } },
    { environment: { SAG_TOKEN: token } },
    { override: { apiBasePath: "/other/api/v1" } }, { store: "memory" },
    { override: { authMode: "device", apiBasePath: "/client/v1/api" } },
  ]) {
    const { write, calls } = await fixture(change);
    await rejects(write(source), "CONFIG_CONFLICT", 50);
    assert.deepEqual(calls, []);
  }
});

test("unrecognized service or auth mode receives no credential, no /system/dsh probe", async () => {
  for (const [step, response] of [
    [1, { ...root, name: "unknown" }], [1, {}],
    [2, { ...mode, mode: "password" }], [2, { mode: "other" }], [2, {}],
  ]) {
    const { write, calls } = await fixture({ respond: r => r.step === step && Response.json(response) });
    await rejects(write(source), "CONFIG_CONFLICT", 50);
    assert.deepEqual(calls, preflight.slice(0, step));
  }
});

test("moving a profile to another port cannot replay its previous service's receipt", async () => {
  const operationKey = "another-endpoint-01";
  const original = await fixture();
  await original.write(source, { operationKey });
  const other = await fixture({ home: original.home, override: { url: "http://127.0.0.1:8001" } });
  await assert.rejects(other.inspect(operationKey), { code: "RESOURCE_NOT_FOUND" });
  await rejects(other.write(source, { operationKey }), "CONFIG_CONFLICT", 50);
  assert.deepEqual(other.calls, [...preflight, ...preflight]);
});

test("invalid user response never becomes an operation grant", async () => {
  const { write, calls } = await fixture({ respond: r => r.step === 3 && Response.json({ id: "", token }) });
  await rejects(write(source), "INVALID_RESPONSE", 70);
  assert.deepEqual(calls, preflight);
});

for (const [step, status, code, exit, reason] of [
  [2, 404, "RESOURCE_NOT_FOUND", 30],
  [3, 401, "AUTH_REQUIRED", 20, "unauthorized"], [3, 401, "AUTH_EXPIRED", 20, "expired_token"],
  [3, 403, "PERMISSION_DENIED", 21],
  [5, 401, "AUTH_REQUIRED", 20, "unauthorized"], [5, 403, "PERMISSION_DENIED", 21],
  [5, 409, "DOCUMENT_NOT_READY", 31], [5, 422, "INVALID_ARGUMENT", 2],
  [5, 429, "RATE_LIMITED", 10], [5, 503, "SERVICE_NOT_READY", 11],
]) {
  test("step " + step + " HTTP " + status + " -> " + code + ", no retry or secret in diagnostics", async () => {
    const { write, calls } = await fixture({
      respond: r => r.step === step && Response.json({
        error: { code: reason ?? token, message: "Bearer " + token, confirmation_token: token },
      }, { status, headers: { "x-request-id": token } }),
    });
    await rejects(write(source), code, exit, status);
    assert.deepEqual(calls, creation.slice(0, step));
  });
}

test("redirects at discovery and submission never reach another origin", async () => {
  for (const step of [1, 3, 5]) {
    const { write, calls } = await fixture({
      respond: r => r.step === step && Response.redirect("https://example.invalid/", 307),
    });
    await rejects(write(source), "INVALID_RESPONSE", 70, 307);
    assert.deepEqual(calls, creation.slice(0, step));
  }
});

test("a mismatched receipt and invalid JSON are not accepted or replayed", async () => {
  for (const body of ["{", JSON.stringify({ id: "D", source_id: "wrong" })]) {
    const { write, calls } = await fixture({
      respond: r => r.step === 4 && new Response(body, { status: 201 }),
    });
    await rejects(write(text), "INVALID_RESPONSE", 70);
    assert.equal(calls.length, 4);
  }
});

test("offline and failed write transport do not leak a cause or fall back to another identity", async () => {
  for (const step of [1, 5]) {
    const { write, calls } = await fixture({
      respond(r) { if (r.step === step) throw new TypeError(token); },
    });
    await rejects(write(source), "NETWORK_UNREACHABLE", 10);
    assert.deepEqual(calls, creation.slice(0, step));
  }
});

test("connection and upload deadlines stop stalled requests without replay", async () => {
  for (const [step, input] of [[1, source], [5, { operation: "documents.upload", sourceId: "S_1", file }]]) {
    const { write, calls } = await fixture({
      override: { timeouts: { connectionMs: step === 1 ? 15 : 500, uploadMs: 15 } },
      async respond(r) { if (r.step === step) await delay(250, null, { signal: r.signal }); },
    });
    await rejects(write(input), "REQUEST_TIMEOUT", 10);
    assert.equal(calls.length, step);
  }
});

test("cancellation before discovery, during identity check or while reading the receipt returns 130", async () => {
  for (const step of [0, 3, 5]) {
    const controller = new AbortController();
    const { write, calls } = await fixture({
      respond(r) {
        if (step === 3 && r.step === step) controller.abort(token);
        if (step === 5 && r.step === step) {
          return new Response(new ReadableStream({
            start(stream) {
              r.signal.addEventListener("abort", () => stream.error(r.signal.reason));
              queueMicrotask(() => controller.abort(token));
            },
          }), { status: 201 });
        }
      },
    });
    if (!step) controller.abort(token);
    await rejects(write(source, { signal: controller.signal }), "REQUEST_CANCELLED", 130);
    assert.equal(calls.length, step);
  }
});
