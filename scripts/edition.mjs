/** Local editions. Never persist a "current customer" in the checkout or shell. */
import { spawn, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import {
  copyFileSync, existsSync, lstatSync, mkdirSync, readdirSync, readFileSync,
  realpathSync, symlinkSync, unlinkSync, watch,
} from "node:fs";
import { createServer } from "node:net";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { parseArgs } from "node:util";

const repo = fileURLToPath(new URL("../", import.meta.url));
const web = path.join(repo, "apps/web");
const api = path.join(repo, "apps/api");
const windows = process.platform === "win32";
const host = "127.0.0.1";

function port(value) {
  if (!/^[1-9]\d{0,4}$/.test(value) || Number(value) > 65535) throw new Error("Invalid port");
  return Number(value);
}

function readProfile(id) {
  if (!id || !/^[a-z][a-z0-9-]{0,31}$/.test(id)) throw new Error("Invalid edition ID");
  const file = path.join(repo, "editions", id, "profile.json");
  if (!existsSync(file)) throw new Error(`Unknown edition: ${id}`);
  const profile = JSON.parse(readFileSync(file, "utf8"));
  if (profile?.id !== id || !Array.isArray(profile.features) || profile.features.length ||
      ![profile.web, profile.agent, profile.slogan].every(s => typeof s === "string" && s.trim())) {
    throw new Error(`Invalid profile or unsupported features: ${id}`);
  }
  return file;
}

export function editionPlan(id, options = {}) {
  const file = readProfile(id);
  // The browser origin stays stable even when new editions are added.
  const slot = createHash("sha256").update(id).digest().readUInt16BE() % 1000;
  const webPort = port(options["web-port"] ?? 3100 + slot);
  const apiPort = port(options["api-port"] ?? 8100 + slot);
  if (apiPort === webPort) throw new Error("API and Web require different ports");
  const apiUrl = `http://${host}:${apiPort}`;
  const webUrl = `http://${host}:${webPort}`;
  const home = options["data-home"] ?? path.join(repo, ".data/editions");
  if (!home.trim()) throw new Error("Empty data home");
  const root = path.resolve(home, id);
  const connection = path.join(root, "connection.json");
  const clientEnv = {
    AIM_EDITION_ID: id,
    SAG_DSH_PUBLIC_URL: apiUrl,
    SAG_DSH_CONNECTION_FILE: connection,
    KG_DSH_CONNECTION_FILE: connection,
    DSH_HOME: path.join(root, "dsh"),
    SAG_CLI_CONFIG: path.join(root, "aimkb", "config.yaml"),
    SAG_CLIENT_PUBLIC_URL: apiUrl,
    SAG_CLIENT_WEB_URL: webUrl,
    SAG_DESKTOP_PORT: String(apiPort),
    SAG_DESKTOP_API_PORT: String(apiPort),
  };
  return {
    id, root, webPort, apiPort, apiUrl, webUrl, clientEnv,
    apiEnv: {
      ...clientEnv,
      PYTHON_DOTENV_DISABLED: "1",
      SAG_EDITION_FILE: file,
      SAG_DATABASE_URL: "sqlite+aiosqlite:///./sag.db",
      SAG_DATA_DIR: path.join(root, "engine"),
      SAG_UPLOAD_DIR: path.join(root, "uploads"),
      SAG_DSH_LOCAL_DISCOVERY: "false",
      SAG_CORS_ORIGINS: webUrl,
    },
    webEnv: { NEXT_PUBLIC_API_BASE: apiUrl, NEXT_PUBLIC_AIM_EDITION: id },
  };
}

export function childEnv(values, inherited = process.env) {
  const env = Object.fromEntries(Object.entries(inherited).filter(
    ([key]) => !/^(SAG_|AIM_|DSH_|KG_|NEXT_PUBLIC_|PYTHONPATH$|NODE_ENV$)/i.test(key),
  ));
  return { ...env, ...values };
}

function checkPort(number) {
  return new Promise((resolve, reject) => {
    const server = createServer();
    server.once("error", error => reject(error.code === "EADDRINUSE"
      ? new Error(`Port ${number} is in use. Choose another --api-port or --web-port.`) : error));
    server.listen(number, host, () => server.close(resolve));
  });
}

function localDirectory(dir) {
  let parent = dir;
  while (!existsSync(parent)) {
    if (parent === path.dirname(parent)) throw new Error(`Unavailable directory: ${dir}`);
    parent = path.dirname(parent);
  }
  if (path.relative(realpathSync(parent), parent)) throw new Error(`Redirected directory: ${dir}`);
  mkdirSync(dir, { recursive: true });
}

function prepareRoot(root) {
  for (let dir = path.dirname(root); dir !== path.dirname(dir); dir = path.dirname(dir)) {
    if ([".edition", "sag.db"].some(name => existsSync(path.join(dir, name)))) {
      throw new Error(`Do not nest editions inside an existing library: ${dir}`);
    }
  }
  localDirectory(root);
}

// Next's route scanner skips directory junctions on Windows. Mirror only the
// small app tree, including file additions and deletions during development.
function mirrorRoutes(dir) {
  const source = path.join(web, "app");
  const target = path.join(dir, "app");
  localDirectory(target);
  function files(root) {
    return readdirSync(root, { recursive: true, withFileTypes: true })
      .filter(entry => {
        if (entry.isSymbolicLink()) throw new Error(`Redirected route: ${entry.name}`);
        return entry.isFile();
      })
      .map(entry => path.relative(root, path.join(entry.parentPath, entry.name)));
  }
  function sync() {
    const routes = new Set(files(source));
    for (const name of files(target)) {
      if (!routes.has(name)) unlinkSync(path.join(target, name));
    }
    for (const name of routes) {
      const from = path.join(source, name);
      const to = path.join(target, name);
      if (existsSync(to)) {
        if (lstatSync(to).nlink > 1) throw new Error(`Shared route file: ${to}`);
        if (readFileSync(to).equals(readFileSync(from))) continue;
      }
      mkdirSync(path.dirname(to), { recursive: true });
      copyFileSync(from, to);
    }
  }
  sync();
  watch(source, { recursive: true, persistent: false }, sync);
}

function prepareWeb({ id, webPort }) {
  // Next writes next-env.d.ts and tsconfig.json as well as its cache. Keep these
  // per edition and link source directories so edits still hot-reload.
  const dir = path.join(repo, "output/editions", id, `dev-${webPort}`);
  localDirectory(dir);
  mirrorRoutes(dir);
  for (const name of ["components", "hooks", "i18n", "lib", "messages", "public", "node_modules"]) {
    const source = path.join(web, name);
    const target = path.join(dir, name);
    if (!existsSync(target)) symlinkSync(source, target, windows ? "junction" : "dir");
    if (realpathSync(target) !== realpathSync(source)) throw new Error(`Unexpected Web path: ${target}`);
  }
  for (const name of ["package.json", "middleware.ts", "next.config.mjs", "postcss.config.mjs", "tailwind.config.ts", "tsconfig.json"]) {
    const target = path.join(dir, name);
    const existing = lstatSync(target, { throwIfNoEntry: false });
    if (existing && (!existing.isFile() || existing.nlink > 1)) throw new Error(`Unexpected file: ${target}`);
    copyFileSync(path.join(web, name), target);
  }
  return dir;
}

async function dev(plan) {
  const python = path.join(api, ".venv", windows ? "Scripts/python.exe" : "bin/python");
  const next = path.join(web, "node_modules/next/dist/bin/next");
  for (const number of [plan.apiPort, plan.webPort]) await checkPort(number);
  if (!existsSync(python) || !existsSync(next)) throw new Error("Install API and Web dependencies first (docs/startup.md)");
  prepareRoot(plan.root);

  const children = [];
  let stopping = false;
  function stop(code = 0) {
    if (stopping) return;
    stopping = true;
    process.exitCode = code;
    for (const child of children.reverse()) {
      if (!child.pid || child.exitCode !== null || child.signalCode) continue;
      if (windows) {
        spawnSync("taskkill", ["/pid", String(child.pid), "/t", "/f"], { windowsHide: true });
      } else {
        try { process.kill(-child.pid, "SIGTERM"); }
        catch (error) { if (error.code !== "ESRCH") child.kill("SIGTERM"); }
      }
    }
  }
  function start(command, args, cwd, env) {
    const child = spawn(command, args, {
      cwd, env: childEnv(env), stdio: "inherit", detached: !windows, windowsHide: true,
    });
    children.push(child);
    child.once("error", error => { console.error(error.message); stop(1); });
    child.once("exit", () => stop(1));
  }
  process.once("SIGINT", () => stop());
  process.once("SIGTERM", () => stop());
  if (process.send) process.once("disconnect", () => stop());
  try {
    start(python, ["-I", "-B", "-X", "utf8", "-m", "uvicorn", "sag_api.main:app", "--app-dir", api,
      "--host", host, "--port", String(plan.apiPort)], plan.root, plan.apiEnv);
    const deadline = Date.now() + 120_000;
    while (!stopping) {
      const response = await fetch(`${plan.apiUrl}/api/v1/system/health`, {
        redirect: "error", signal: AbortSignal.timeout(1500),
      }).catch(() => null);
      if (response?.ok) {
        const health = await response.json();
        if (health.status !== "ok" || health.edition !== plan.id) throw new Error("API edition mismatch");
        break;
      }
      if (Date.now() > deadline) throw new Error("Edition API startup timed out");
      await delay(300);
    }
    if (stopping) return;
    start(process.execPath, [next, "dev", "--hostname", host, "--port", String(plan.webPort)],
      prepareWeb(plan), plan.webEnv);
    console.log(`[${plan.id}] Web ${plan.webUrl} | API ${plan.apiUrl} | Data ${plan.root}`);
  } catch (error) {
    stop(1);
    throw error;
  }
}

const clients = {
  aimkb: "integrations/aimkb-cli/dist/cli.js",
  "dsh-kg": "integrations/dsh-kg/packages/dsh-kg/lib/cli.js",
};

function runClient(plan, command, args) {
  const entry = path.join(repo, clients[command]);
  if (!existsSync(entry)) throw new Error(`Build ${command} first (docs/startup.md)`);
  if (!existsSync(plan.clientEnv.SAG_DSH_CONNECTION_FILE)) throw new Error(`Start edition ${plan.id} first`);
  const result = spawnSync(process.execPath, [entry, ...args], {
    env: childEnv(plan.clientEnv), stdio: "inherit", windowsHide: true,
  });
  if (result.error) throw result.error;
  process.exitCode = result.status ?? 1;
}

if (process.argv[1] && !path.relative(process.argv[1], fileURLToPath(import.meta.url))) {
  try {
    const args = process.argv.slice(2);
    const separator = args.indexOf("--");
    const { positionals, values } = parseArgs({
      args: separator < 0 ? args : args.slice(0, separator),
      allowPositionals: true,
      options: { "web-port": { type: "string" }, "api-port": { type: "string" }, "data-home": { type: "string" } },
    });
    const [command, id] = positionals;
    const client = Object.hasOwn(clients, command);
    if (positionals.length !== 2 || (!client && (!["dev", "env"].includes(command) || separator >= 0))) {
      throw new Error("Usage: node scripts/edition.mjs <dev|env|aimkb|dsh-kg> <id> [--web-port N] [--api-port N] [--data-home DIR] [-- CLIENT_ARGS]");
    }
    const plan = editionPlan(id, values);
    if (client) runClient(plan, command, separator < 0 ? [] : args.slice(separator + 1));
    else if (command === "env") console.log(JSON.stringify(plan.clientEnv, null, 2));
    else await dev(plan);
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
