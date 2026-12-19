import assert from "node:assert/strict";
import { after } from "node:test";
import { mkdtemp, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { basename, dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { build } from "esbuild";

// Exercise the internal runtime without registering a hidden CLI command or
// loading a real profile. Even a missing fetch override must never hit port 8000.
const realFetch = globalThis.fetch;
after(() => { globalThis.fetch = realFetch; });
globalThis.fetch = async () => { throw new Error("Real network disabled in local-write tests"); };
const { outputFiles } = await build({
  stdin: {
    contents: 'export * from "./runtime-context.ts"; export { loginLocalProfile } from "./knowledge/local-write.ts";',
    resolveDir: fileURLToPath(new URL("../../src/products/sag-personal/", import.meta.url)),
  },
  bundle: true, write: false, platform: "node", format: "esm", target: "node20.19",
  plugins: [{
    name: "resolve-installed-dependencies",
    setup(builder) {
      builder.onResolve({ filter: /^[@a-zA-Z]/ },
        ({ path, kind }) => kind === "entry-point" ? undefined : { path: import.meta.resolve(path), external: true });
    },
  }],
});
const { createRuntimeContext, loginLocalProfile } = await import("data:text/javascript;base64," +
  Buffer.from(outputFiles[0].contents).toString("base64"));

const origin = "http://127.0.0.1:8000";
const api = "/api/v1";
const token = "synthetic.local.session";
const profile = {
  url: origin, credentialRef: "sag-cli/aim-local", apiBasePath: api,
  deployment: "standard", authMode: "legacy", credentialStore: "keychain",
};
const source = { operation: "sources.create", name: "合成资料" };
const document = { sourceId: "S_1", documentId: "D-2" };
const text = { operation: "documents.ingest", sourceId: document.sourceId, text: "虚拟内容", title: "样本" };
const preflight = [
  ["GET", "/", false], ["GET", api + "/auth/status", false], ["GET", api + "/auth/me", true],
];
const createCall = ["POST", api + "/sources", true];
const deleteReads = ["/sources/S_1", "/sources/S_1/documents", "/sources/S_1/documents/D-2"]
  .map(path => ["GET", api + path, true]);
const approveDelete = async prompt => {
  assert.match(prompt, /virtual\.txt.*D-2.*Test source.*S_1.*other documents remain/);
  return true;
};
const root = { name: "SAG", version: "1.9.2", docs: "/docs" };
const mode = { mode: "local", registration_required: false, registration_open: false };
const user = { id: "user1", email: "", name: "用户", created_at: "2026-01-01T00:00:00Z" };

async function fixture({
  home,
  profileName = "aim-local",
  override = {}, environment = {}, options = {}, credential = token, store = "keychain",
  respond = () => undefined,
} = {}) {
  if (!home) {
    const parent = resolve(tmpdir());
    home = await mkdtemp(join(parent, "sag-local-write-"));
    const temp = home;
    after(async () => {
      assert.equal(dirname(resolve(temp)), parent);
      assert.ok(basename(temp).startsWith("sag-local-write-"));
      await rm(temp, { recursive: true, force: true, maxRetries: 3 });
    });
  }
  const calls = [], bodies = [], reads = [];
  const selected = { ...profile, credentialRef: "sag-cli/" + profileName, ...override };
  const config = { currentProfile: profileName, profiles: { [profileName]: selected } };
  const context = await createRuntimeContext({
    options, environment,
    configStore: { filePath: join(home, "config.yaml"), async load() { return config; } },
    credentialStore: { kind: store, async get(key) { reads.push(key); return credential; } },
    createClient(clientOptions) {
      clientOptions.fetchImplementation = async (url, init) => {
        const { method, signal, body } = init;
        const path = new URL(url).pathname;
        const headers = new Headers(init.headers);
        const tracking = method === "GET" && /^\/api\/v1\/(?:jobs\/|sources(?:\/|$)|system\/capabilities$)/u.test(path);
        assert.equal(String(url), selected.url + path);
        assert.equal(init.redirect, tracking || path === api + "/auth/login" ? "error" : "manual");
        const auth = headers.has("authorization");
        if (auth) assert.ok(headers.get("authorization") === "Bearer " + (credential ?? token));
        assert.equal(headers.has("idempotency-key"), false);
        calls.push([method, path, auth]);
        if (method === "GET") assert.equal(body, undefined);
        if (typeof body === "string") assert.equal(headers.get("content-type"), "application/json");
        if (body instanceof FormData) assert.equal(headers.has("content-type"), false);
        bodies.push(typeof body === "string" ? JSON.parse(body) : body);
        const custom = await respond({ path, method, signal, step: calls.length });
        if (custom) return custom;
        if (method === "GET" && path === "/") return Response.json(root);
        if (method === "GET" && path === api + "/auth/status") return Response.json(mode);
        if (method === "POST" && path === api + "/auth/login") return Response.json({ access_token: token, user });
        if (method === "GET" && path === api + "/auth/me") return Response.json(user);
        if (method === "GET" && path === api + "/system/capabilities")
          return Response.json({ max_upload_mb: 2, allowed_upload_exts: [".txt"] });
        if (method === "POST" && path === api + "/sources") return Response.json({ id: "S_1", secret: token }, { status: 201 });
        if (method === "GET" && path === api + "/sources") return Response.json([]);
        if (method === "GET" && path === api + "/sources/S_1") return Response.json({
          id: document.sourceId, name: "Test source", description: "", status: "active", source_type: "document",
          connector_kind: "file_upload", document_count: 2, chunk_count: 2, event_count: 2,
          created_at: user.created_at, updated_at: user.created_at,
        });
        const item = {
          id: document.documentId, source_id: document.sourceId, status: "ready", progress: 100, has_publication: true,
          filename: "virtual.txt", content_type: "text/plain", size_bytes: 7, chunk_count: 1, event_count: 1,
          token_usage: 0, error: null, created_at: user.created_at, updated_at: user.created_at,
        };
        if (method === "GET" && path === api + "/sources/S_1/documents/D-2") return Response.json(item);
        if (method === "GET" && path === api + "/sources/S_1/documents") {
          const rows = [{ ...item, id: "control", filename: "control.txt" }];
          if (!calls.some(([m]) => m === "DELETE")) rows.push(item);
          return Response.json(rows);
        }
        assert.fail("Unexpected local SAG request: " + method + " " + path);
      };
      return {};
    },
  });
  assert.deepEqual(calls, []);
  const login = name => loginLocalProfile(context.connection, context.clientOptions, store, name);
  return { write: context.localWrite, inspect: context.getLocalOperation, login, home, calls, bodies, reads };
}

export { fixture, token, profile, origin, api, source, document, text, preflight, createCall, root, mode, user,
  approveDelete, deleteReads };
