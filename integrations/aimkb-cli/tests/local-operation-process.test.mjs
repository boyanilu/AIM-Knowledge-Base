import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { once } from "node:events";
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { basename, dirname, join, resolve } from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { build } from "esbuild";

// Send the bundled runtime over stdin, leaving no compiled files in the project.
const { outputFiles } = await build({
  entryPoints: [fileURLToPath(new URL("../src/products/sag-personal/runtime-context.ts", import.meta.url))],
  write: false, bundle: true, platform: "node", format: "esm", target: "node20.19",
  plugins: [{
    name: "resolve-installed-dependencies",
    setup(builder) {
      builder.onResolve({ filter: /^[@a-zA-Z]/ },
        ({ path, kind }) => kind === "entry-point" ? undefined : { path: import.meta.resolve(path), external: true });
    },
  }],
});
const runtimeUrl = "data:text/javascript;base64," + Buffer.from(outputFiles[0].contents).toString("base64");
const exec = promisify(execFile);

// Each invocation runs in a fresh Node process. The append-only mock receipt
// counter is independent of the CLI's operation journal and survives an exit.
async function worker(runtimeUrl, action) {
  globalThis.fetch = () => process.exit(91); // Never connect to a real listener.
  const { appendFileSync, existsSync } = await import("node:fs");
  const { resolve } = await import("node:path");
  const { setTimeout: delay } = await import("node:timers/promises");
  const { createRuntimeContext } = await import(runtimeUrl);
  const origin = "http://127.0.0.1:8000";
  const profile = {
    url: origin, credentialRef: "sag-cli/aim-local", apiBasePath: "/api/v1",
    deployment: "standard", authMode: "legacy", credentialStore: "keychain",
  };
  const key = "synthetic-key-01";
  const input = { operation: "documents.ingest", sourceId: "S_1", text: "synthetic-private-body" };
  const token = "synthetic.local.session";
  const peer = action === "race-a" ? "race-b" : action === "race-b" ? "race-a" : null;
  const context = await createRuntimeContext({
    options: {}, environment: {},
    configStore: {
      filePath: resolve("config.yaml"),
      async load() { return { version: 2, currentProfile: "aim-local", profiles: { "aim-local": profile } }; },
    },
    credentialStore: { kind: "keychain", async get() { return token; } },
    createClient(options) {
      options.fetchImplementation = async (url, init) => {
        const path = new URL(url).pathname;
        if (url !== origin + path || init.redirect !== "manual") process.exit(92);
        const auth = new Headers(init.headers).get("authorization");
        const expected = path === "/" || path === "/api/v1/auth/status" ? null : "Bearer " + token;
        if (auth !== expected) process.exit(93);
        if (init.method === "GET") {
          if (path === "/") return Response.json({ name: "SAG", version: "1.9.2", docs: "/docs" });
          if (path === "/api/v1/auth/status") {
            return Response.json({ mode: "local", registration_required: false, registration_open: false });
          }
          if (path === "/api/v1/auth/me") {
            if (peer) {
              // Both workers must finish preflight before either can claim a fresh key.
              appendFileSync(action, "ready");
              while (!existsSync(peer)) await delay(5);
            }
            return Response.json({ id: "user1", email: "", name: "Test", created_at: "2026-01-01T00:00:00Z" });
          }
          process.exit(94);
        }
        if (init.method !== "POST" || path !== "/api/v1/sources/S_1/documents/ingest"
          || JSON.parse(init.body).text !== input.text) process.exit(95);
        appendFileSync("accepted", "POST\n");
        if (action === "crash") process.exit(77);
        if (action === "hold") {
          process.stdout.write("accepted\n");
          while (!existsSync("release")) await delay(20);
        }
        return Response.json({ id: "D-2", source_id: "S_1", job_id: "J3" }, { status: 201 });
      };
      return {};
    },
  });
  if (action === "inspect") return (await context.getLocalOperation(key)).outcome;
  try {
    return (await context.localWrite(input, { operationKey: key })).outcome;
  } catch (error) {
    if ((action === "retry" || peer) && error.metadata?.details?.outcome === "unknown") return "blocked";
    throw error;
  }
}

async function fixture(t) {
  const parent = resolve(tmpdir());
  const home = await mkdtemp(join(parent, "sag-process-test-"));
  t.after(async () => {
    assert.equal(dirname(resolve(home)), parent);
    assert.ok(basename(home).startsWith("sag-process-test-"));
    await rm(home, { recursive: true, force: true });
  });
  const env = {
    HOME: home, USERPROFILE: home, APPDATA: home, LOCALAPPDATA: home, TEMP: home, TMP: home, TMPDIR: home,
    PATH: home, SAG_CLI_CONFIG: join(home, "config.yaml"),
  };
  if (process.platform === "win32") env.SystemRoot = process.env.SystemRoot;
  function run(action) {
    const result = exec(process.execPath, ["--input-type=module", "-"], {
      env, cwd: home, timeout: 30000, windowsHide: true,
    });
    const script = "(" + worker.toString() + ")(" + JSON.stringify(runtimeUrl) + "," + JSON.stringify(action) + ")";
    result.child.stdin.end(script + ".then(console.log).catch(e => { console.error(e.code || e.name); process.exitCode = 1; });");
    return result;
  }
  return { home, run };
}

test("exit immediately after acceptance leaves the key unknown across restarts and never resubmits", async t => {
  const { home, run } = await fixture(t);
  await assert.rejects(run("crash"), { code: 77 });
  assert.equal((await run("inspect")).stdout.trim(), "unknown");
  assert.equal((await run("retry")).stdout.trim(), "blocked");
  assert.equal((await run("inspect")).stdout.trim(), "unknown");
  assert.equal(await readFile(join(home, "accepted"), "utf8"), "POST\n");
});

test("a second process cannot submit the same key while the first is waiting for its response", async t => {
  const { home, run } = await fixture(t);
  const first = run("hold");
  try {
    const ready = once(first.child.stdout, "data").then(([data]) => data.toString().trim());
    assert.equal(await Promise.race([ready, first]), "accepted");
    assert.equal((await run("retry")).stdout.trim(), "blocked");
  } finally {
    await writeFile(join(home, "release"), "");
    assert.equal((await first).stdout.trim(), "accepted\nconfirmed");
  }
  assert.equal((await run("inspect")).stdout.trim(), "confirmed");
  assert.equal((await run("retry")).stdout.trim(), "confirmed");
  assert.equal(await readFile(join(home, "accepted"), "utf8"), "POST\n");
});

test("two processes racing for a fresh key leave one confirmed operation and one actual submission", async t => {
  const { home, run } = await fixture(t);
  const results = await Promise.allSettled([run("race-a"), run("race-b")]);
  const outcomes = results.map(result => {
    if (result.status === "rejected") throw result.reason;
    return result.value.stdout.trim();
  });
  assert.ok(outcomes.includes("confirmed"));
  assert.ok(outcomes.every(value => value === "confirmed" || value === "blocked"));
  assert.equal((await run("inspect")).stdout.trim(), "confirmed");
  assert.equal(await readFile(join(home, "accepted"), "utf8"), "POST\n");
  const journal = await readFile(join(home, "local-operations.json"), "utf8");
  assert.equal(JSON.parse(journal).entries.length, 1);
  assert.doesNotMatch(journal, /synthetic-private-body|synthetic\.local\.session|Bearer /i);
});
