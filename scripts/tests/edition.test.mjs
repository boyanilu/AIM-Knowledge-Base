import assert from "node:assert/strict";
import { execFile } from "node:child_process";
import { once } from "node:events";
import { copyFile, mkdir, mkdtemp, readFile, readdir, realpath, rm, writeFile } from "node:fs/promises";
import { createServer } from "node:net";
import { tmpdir } from "node:os";
import path from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { childEnv, editionPlan, localModels } from "../edition.mjs";
import { readEditionProfile } from "../edition-profile.cjs";

const script = fileURLToPath(new URL("../edition.mjs", import.meta.url));
const run = promisify(execFile);
async function temporary(t) {
  const home = await mkdtemp(path.join(await realpath(tmpdir()), "aim-edition-"));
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

test("server storage gets an isolated root and private configuration only in the API", () => {
  const local = editionPlan("b");
  const server = editionPlan("b", { "server-storage": true });
  assert.notEqual(server.root, local.root);
  assert.equal(server.root, path.resolve(path.dirname(script), "../.data/server-editions/b"));
  assert.equal(server.apiEnv.SAG_EDITION_SERVER_STORAGE, "true");
  assert.equal(local.apiEnv.SAG_EDITION_SERVER_STORAGE, "false");
  assert.equal(local.apiEnv.SAG_DATABASE_URL, "sqlite+aiosqlite:///./sag.db");
  const inherited = { SAG_DATABASE_URL: "foreign", SAG_SAG_DM_PASSWORD: "secret" };
  for (const values of [server.apiEnv, server.clientEnv, server.webEnv]) {
    const env = childEnv(values, inherited);
    assert.equal(env.SAG_DATABASE_URL, undefined);
    assert.equal(env.SAG_SAG_DM_PASSWORD, undefined);
  }
  assert.equal(server.clientEnv.SAG_EDITION_SERVER_STORAGE, undefined);
  assert.equal(server.webEnv.SAG_EDITION_SERVER_STORAGE, undefined);
});

test("desktop and plugins use the selected public configuration and the same edition root", async () => {
  const plans = ["default", "a", "b"].map(id => editionPlan(id, { desktop: true, dsh: true }));
  assert.deepEqual(plans.map(plan => plan.id), ["default", "a", "b"]);
  assert.deepEqual(plans.map(plan => plan.profile.features), [["jev"], [], ["pcd"]]);
  assert.equal(new Set(plans.flatMap(p => [p.webPort, p.apiPort, p.dshPort])).size, 9);
  for (const plan of plans) {
    const ordinary = editionPlan(plan.id);
    assert.equal(plan.root, ordinary.root);
    assert.deepEqual(plan.clientEnv, ordinary.clientEnv);
    assert.equal(plan.webEnv.SAG_DESKTOP_BUILD, "true");
    assert.equal(plan.webEnv.SAG_EDITION_FILE, plan.apiEnv.SAG_EDITION_FILE);
    assert.equal(plan.apiEnv.SAG_EDITION_FILE, plan.clientEnv.SAG_EDITION_FILE);
    assert.equal(plan.apiEnv.SAG_EDITION_FILE, path.resolve(path.dirname(script), "../editions", plan.id, "profile.json"));
    const expected = JSON.parse(await readFile(plan.apiEnv.SAG_EDITION_FILE, "utf8"));
    assert.equal(plan.profile.id, plan.id);
    for (const key of ["web", "agent", "slogan"]) {
      assert.equal(plan.profile[key], expected[key].replace(/^\p{White_Space}+|\p{White_Space}+$/gu, ""));
    }
  }
  assert.throws(() => editionPlan("a", { dsh: true, "dsh-port": "8963" }), /different ports/);
});

test("edition labels follow the API's Unicode whitespace and 100 code point limits", async t => {
  const home = await temporary(t);
  const file = path.join(home, "a", "profile.json");
  await mkdir(path.dirname(file));
  const limit = "🚀".repeat(100);
  const profile = { id: "a", web: " \u0085" + limit + "\u3000", agent: "\ufeffNew", slogan: "Demo", features: [] };
  await writeFile(file, JSON.stringify(profile));
  assert.deepEqual(readEditionProfile(file, "a"), { ...profile, web: limit });
  for (const web of ["\ufeff" + limit, "\u0085"]) {
    await writeFile(file, JSON.stringify({ ...profile, web }));
    assert.throws(() => readEditionProfile(file, "a"), /Invalid profile/);
  }
});

test("switching editions does not inherit a backend, port, credential or CLI profile", () => {
  const inherited = {
    PATH: "/bin", SAG_DATABASE_URL: "previous", Sag_Data_Dir: "previous", SAG_SECRET_KEY: "previous",
    SAG_SAG_VECTOR_PROVIDER: "es", SAG_TOKEN: "previous", SAG_PROFILE: "previous",
    NEXT_PUBLIC_API_BASE: "previous", DSH_HOME: "previous", KG_DSH_CONNECTION_FILE: "previous",
    AIM_EDITION_ID: "previous", SAG_DESKTOP_PORT: "8000",
    OPENAI_API_KEY: "previous", DEEPSEEK_API_KEY: "previous", OLLAMA_HOST: "previous",
  };
  const plan = editionPlan("b", { "web-port": "3189", "api-port": "8189" });
  assert.equal(plan.clientEnv.SAG_DESKTOP_API_PORT, "8189");
  assert.equal(plan.clientEnv.SAG_DESKTOP_PORT, "8189");
  assert.equal(plan.webUrl, "http://localhost:3189");
  for (const values of [plan.apiEnv, plan.clientEnv, plan.webEnv]) {
    assert.deepEqual(childEnv(values, inherited), { PATH: "/bin", ...values });
  }
  assert.equal(inherited.SAG_DESKTOP_PORT, "8000");
});

test("only the selected library may opt into local model servers without forwarding .env", async t => {
  const home = await temporary(t);
  const plan = editionPlan("b", { "data-home": home });
  let models = path.join(home, "local models");
  await mkdir(path.join(models, "manifests"), { recursive: true });
  await mkdir(plan.root);
  const file = path.join(plan.root, ".env");
  const marker = path.join(plan.root, ".edition");
  const configure = url => writeFile(file, [
    "SAG_LLM_API_KEY=private",
    "AIM_OLLAMA_LLM_DIR='" + models + "'",
    "SAG_LLM_BASE_URL=" + url,
  ].join("\n"));
  assert.deepEqual(localModels(plan), []);
  await configure("http://127.0.0.1:16540/v1");
  await writeFile(marker, "a");
  assert.throws(() => localModels(plan), /private configuration/);
  await writeFile(marker, "b");
  const servers = localModels(plan);
  assert.equal(servers.length, 1);
  assert.equal(servers[0].env.OLLAMA_HOST, "127.0.0.1:16540");
  assert.equal(servers[0].env.OLLAMA_MODELS, models);
  assert.ok(Object.keys(servers[0].env).every(key => key.startsWith("OLLAMA_")));
  assert.equal(servers[0].env.SAG_LLM_API_KEY, undefined);
  models = path.join(home, "private", "local models");
  await mkdir(path.join(models, "manifests"), { recursive: true });
  await configure("http://127.0.0.1:16540/v1");
  assert.deepEqual(localModels(plan), [{ ...servers[0], env: { ...servers[0].env, OLLAMA_MODELS: models } }]);
  await configure(plan.apiUrl + "/v1");
  assert.throws(() => localModels(plan), /dedicated ports/);
  await configure("https://example.com/v1");
  assert.throws(() => localModels(plan), /loopback URL/);
});

test("env is read-only, including in an empty custom home", async t => {
  const home = await temporary(t);
  const { stdout } = await run(process.execPath, [script, "env", "a", "--data-home", home]);
  const env = JSON.parse(stdout);
  assert.equal(env.AIM_EDITION_ID, "a");
  await assert.rejects(run(process.execPath, [script, "build", "unknown", "--desktop"]),
    error => error.code === 1 && error.stderr.includes("Unknown edition"));
  assert.equal(env.SAG_DSH_CONNECTION_FILE, path.join(home, "a", "connection.json"));
  assert.equal(env.SAG_CLI_CONFIG, path.join(home, "a", "aimkb", "config.yaml"));
  assert.deepEqual(await readdir(home), []);
});

test("new profiles work without a branch, invalid profiles and ports fail before startup", async t => {
  for (const id of ["", "A", "../a", "unknown"]) assert.throws(() => editionPlan(id));
  for (const value of ["0", "65536", "8000x", "-1"]) {
    assert.throws(() => editionPlan("a", { "web-port": value }));
  }
  assert.throws(() => editionPlan("a", { "api-port": "3000", "web-port": "3000" }));
  const repo = await temporary(t);
  const profile = path.join(repo, "editions/site-3/profile.json");
  const copy = path.join(repo, "scripts/edition.mjs");
  await mkdir(path.dirname(profile), { recursive: true });
  await mkdir(path.dirname(copy));
  await copyFile(script, copy);
  await copyFile(path.join(path.dirname(script), "edition-profile.cjs"), path.join(repo, "scripts/edition-profile.cjs"));
  const base = { id: "site-3", web: "新知识库", agent: "Agent", slogan: "Hello", features: [] };
  await writeFile(profile, JSON.stringify(base));
  const { stdout } = await run(process.execPath, [copy, "env", base.id]);
  const client = JSON.parse(stdout);
  assert.equal(client.AIM_EDITION_ID, base.id);
  assert.equal(client.SAG_DSH_CONNECTION_FILE, path.join(repo, ".data/editions/site-3/connection.json"));
  await writeFile(profile, JSON.stringify({ ...base, features: ["pcd", "jev"] }));
  assert.deepEqual(readEditionProfile(profile).features, ["pcd", "jev"]);
  const lock = path.join(repo, "output", "editions", ".build.lock");
  await mkdir(path.dirname(lock), { recursive: true });
  await writeFile(lock, "12345");
  await assert.rejects(run(process.execPath, [copy, "build", base.id]),
    error => error.code === 1 && /PID 12345.*child processes/.test(error.stderr));
  assert.equal(await readFile(lock, "utf8"), "12345");
  for (const change of [{ id: "b" }, { features: ["unknown"] }, { features: ["pcd", "pcd"] }, { agent: "" },
    { token: "not-a-public-property" }]) {
    await writeFile(profile, JSON.stringify({ ...base, ...change }));
    await assert.rejects(run(process.execPath, [copy, "dev", base.id]), /Invalid profile/);
  }
  assert.deepEqual((await readdir(repo)).sort(), ["editions", "output", "scripts"]);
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

test("single and repeated POSIX interrupts release both launcher ports during API drain",
  { skip: process.platform === "win32", timeout: 30000 }, async t => {
    const repo = await temporary(t);
    const put = async (name, body) => {
      const file = path.join(repo, name);
      await mkdir(path.dirname(file), { recursive: true });
      await writeFile(file, body, { mode: 0o755 });
    };
    for (const name of ["scripts/edition.mjs", "scripts/edition-profile.cjs", "editions/a/profile.json"]) {
      await put(name, await readFile(path.resolve(path.dirname(script), "..", name)));
    }
    for (const name of ["app", "components", "hooks", "i18n", "lib", "messages", "public"]) {
      await mkdir(path.join(repo, "apps/web", name), { recursive: true });
    }
    for (const name of ["package.json", "middleware.ts", "next.config.mjs", "postcss.config.mjs", "tailwind.config.ts", "tsconfig.json"]) {
      await put("apps/web/" + name, "{}");
    }
    await put("apps/api/.venv/bin/python", `#!/usr/bin/env node
      setTimeout(() => process.exit(1), 8000);
      require("node:fs").writeFileSync("connection.json", '{"instanceId":"test"}');
      process.on("SIGTERM", () => { console.log("API terminated"); process.exit(); });
      require("node:http").createServer((req, res) => {
        if (req.url === "/_desktop/shutdown") {
          console.log("API draining");
          res.end();
          setTimeout(() => { console.log("API drained"); process.exit(); }, 500);
        } else res.end(JSON.stringify({ status:"ok", edition:"a", features:[], instanceId:"test" }));
      }).listen(+process.env.SAG_DESKTOP_API_PORT, "127.0.0.1");
    `);
    await put("apps/web/node_modules/next/dist/bin/next", `
      setTimeout(() => process.exit(1), 8000);
      process.on("SIGTERM", () => { console.log("Web terminated"); process.exit(); });
      require("node:net").createServer().listen(+process.argv.at(-1), "127.0.0.1", () => console.log("Web listening"));
    `);
    const bind = async (port = 0) => {
      const server = createServer().listen(port, "127.0.0.1");
      await once(server, "listening");
      return server;
    };
    const unrelated = await bind();
    t.after(() => unrelated.close());
    for (const repeat of [false, true]) {
      const held = await Promise.all([bind(), bind()]);
      const ports = held.map(server => server.address().port);
      await Promise.all(held.map(server => new Promise(resolve => server.close(resolve))));
      const task = run(process.execPath, ["scripts/edition.mjs", "dev", "a",
        "--api-port", String(ports[0]), "--web-port", String(ports[1])], {
        cwd: repo, timeout: 10000, env: { ...process.env, PATH: path.dirname(process.execPath) + ":" + process.env.PATH },
      });
      let log = "", interrupts = 0;
      task.child.stdout.on("data", data => {
        log += data;
        if ((!interrupts && log.includes("Web listening")) || (repeat && interrupts === 1 && log.includes("API draining"))) {
          interrupts++;
          task.child.kill("SIGINT");
        }
      });
      const { stdout } = await task;
      assert.match(stdout, repeat ? /API terminated/ : /API drained/);
      assert.match(stdout, /Web terminated/);
      for (const port of ports) (await bind(port)).close();
      assert.ok(unrelated.listening);
    }
  });
