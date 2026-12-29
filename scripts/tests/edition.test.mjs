import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { once } from "node:events";
import { copyFile, mkdir, mkdtemp, readdir, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { childEnv, editionPlan } from "../edition.mjs";

const script = fileURLToPath(new URL("../edition.mjs", import.meta.url));
const run = promisify(execFile);
async function temporary(t) {
  const home = await mkdtemp(path.join(tmpdir(), "aim-edition-"));
  t.after(() => rm(home, { recursive: true, force: true }));
  return home;
}

test("one profile selects each origin, storage directory and local client", () => {
  const plans = ["default", "a", "b"].map(id => editionPlan(id));
  assert.equal(new Set(plans.flatMap(p => [p.webPort, p.apiPort])).size, 6);
  for (const { id, apiUrl, webUrl, apiEnv, webEnv, clientEnv, root } of plans) {
    assert.equal(path.basename(root), id);
    assert.equal(apiEnv.SAG_DATABASE_URL, "sqlite+aiosqlite:///./sag.db");
    assert.equal(apiEnv.SAG_DATA_DIR, path.join(root, "engine"));
    assert.equal(apiEnv.SAG_UPLOAD_DIR, path.join(root, "uploads"));
    assert.equal(webEnv.NEXT_PUBLIC_AIM_EDITION, id);
    assert.equal(webEnv.NEXT_PUBLIC_API_BASE, apiUrl);
    assert.equal(apiEnv.SAG_CORS_ORIGINS, webUrl);
    assert.equal(clientEnv.SAG_DSH_PUBLIC_URL, apiUrl);
    assert.equal(clientEnv.SAG_DSH_CONNECTION_FILE, path.join(root, "connection.json"));
    assert.equal(clientEnv.KG_DSH_CONNECTION_FILE, apiEnv.SAG_DSH_CONNECTION_FILE);
    assert.equal(clientEnv.DSH_HOME, path.join(root, "dsh"));
    assert.equal(clientEnv.SAG_CLIENT_WEB_URL, webUrl);
    assert.equal(clientEnv.SAG_CLIENT_PUBLIC_URL, apiUrl);
  }
  assert.deepEqual(editionPlan("a"), plans[1]);
});

test("switching editions does not inherit a backend, port, credential or CLI profile", () => {
  const inherited = {
    PATH: "/bin", SAG_DATABASE_URL: "previous", Sag_Data_Dir: "previous", SAG_SECRET_KEY: "previous",
    SAG_SAG_VECTOR_PROVIDER: "es", SAG_TOKEN: "previous", SAG_PROFILE: "previous",
    NEXT_PUBLIC_API_BASE: "previous", DSH_HOME: "previous", KG_DSH_CONNECTION_FILE: "previous",
    AIM_EDITION_ID: "previous", SAG_DESKTOP_PORT: "8000",
  };
  const plan = editionPlan("b", { "web-port": "3189", "api-port": "8189" });
  assert.equal(plan.clientEnv.SAG_DESKTOP_API_PORT, "8189");
  assert.equal(plan.clientEnv.SAG_DESKTOP_PORT, "8189");
  assert.equal(plan.webUrl, "http://127.0.0.1:3189");
  for (const values of [plan.apiEnv, plan.clientEnv, plan.webEnv]) {
    assert.deepEqual(childEnv(values, inherited), { PATH: "/bin", ...values });
  }
  assert.equal(inherited.SAG_DESKTOP_PORT, "8000");
});

test("env is read-only, including in an empty custom home", async t => {
  const home = await temporary(t);
  const { stdout } = await run(process.execPath, [script, "env", "a", "--data-home", home]);
  const env = JSON.parse(stdout);
  assert.equal(env.SAG_DSH_CONNECTION_FILE, path.join(home, "a", "connection.json"));
  assert.equal(env.SAG_CLI_CONFIG, path.join(home, "a", "aimkb", "config.yaml"));
  assert.deepEqual(await readdir(home), []);
});

test("unsupported editions, features and invalid ports fail before any startup", async t => {
  for (const id of ["", "A", "../a", "unknown"]) assert.throws(() => editionPlan(id));
  for (const value of ["0", "65536", "8000x", "-1"]) {
    assert.throws(() => editionPlan("a", { "web-port": value }));
  }
  assert.throws(() => editionPlan("a", { "api-port": "3000", "web-port": "3000" }));
  const repo = await temporary(t);
  const profile = path.join(repo, "editions/a/profile.json");
  const copy = path.join(repo, "scripts/edition.mjs");
  await mkdir(path.dirname(profile), { recursive: true });
  await mkdir(path.dirname(copy));
  await copyFile(script, copy);
  const base = { id: "a", web: "A", agent: "Agent", slogan: "Hello", features: [] };
  for (const change of [{ id: "b" }, { features: ["pcd"] }, { features: ["x", "x"] }, { agent: "" }]) {
    await writeFile(profile, JSON.stringify({ ...base, ...change }));
    await assert.rejects(run(process.execPath, [copy, "dev", "a"]), /Invalid profile/);
  }
  assert.deepEqual((await readdir(repo)).sort(), ["editions", "scripts"]);
});

test("an occupied port cannot cause a launcher to adopt an existing server or create files", async t => {
  const home = await temporary(t);
  const server = createServer().listen(0, "127.0.0.1");
  t.after(() => server.close());
  await once(server, "listening");
  const port = String(server.address().port);
  await assert.rejects(run(process.execPath, [script, "dev", "b", "--data-home", home,
    "--api-port", port, "--web-port", port === "3101" ? "3102" : "3101"]), /in use/);
  assert.ok(server.listening);
  assert.deepEqual(await readdir(home), []);
});
