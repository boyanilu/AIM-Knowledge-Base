/** Local editions. Never persist a "current customer" in the checkout or shell. */
import { spawn, spawnSync } from "node:child_process";
import { createHash, randomBytes } from "node:crypto";
import {
  copyFileSync, existsSync, lstatSync, mkdirSync, readdirSync, readFileSync,
  realpathSync, symlinkSync, unlinkSync, watch, writeFileSync,
} from "node:fs";
import { createServer } from "node:net";
import { createRequire } from "node:module";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { parseArgs, parseEnv } from "node:util";
import { readEditionProfile } from "./edition-profile.cjs";

const repo = fileURLToPath(new URL("../", import.meta.url));
const web = path.join(repo, "apps/web");
const api = path.join(repo, "apps/api");
const desktop = path.join(repo, "apps/desktop");
const brand = path.join(repo, "integrations/dsh-brand");
const windows = process.platform === "win32";
const host = "127.0.0.1";

function port(value) {
  if (!/^[1-9]\d{0,4}$/.test(value) || Number(value) > 65535) throw new Error("Invalid port");
  return Number(value);
}

export function editionPlan(id, options = {}) {
  if (!id || !/^[a-z][a-z0-9-]{0,31}$/.test(id)) throw new Error("Invalid edition ID");
  const file = path.join(repo, "editions", id, "profile.json");
  if (!existsSync(file)) throw new Error(`Unknown edition: ${id}`);
  const profile = readEditionProfile(file, id);
  // The browser origin stays stable even when new editions are added.
  const slot = createHash("sha256").update(id).digest().readUInt16BE() % 1000;
  const webPort = port(options["web-port"] ?? 3100 + slot);
  const apiPort = port(options["api-port"] ?? 8100 + slot);
  const dshPort = options.dsh ? port(options["dsh-port"] ?? 4100 + slot) : undefined;
  if (apiPort === webPort || dshPort === apiPort || dshPort === webPort) {
    throw new Error("API, Web and DSH require different ports");
  }
  const apiUrl = `http://${host}:${apiPort}`;
  // Next canonicalizes loopback redirects to localhost. Keep the browser,
  // CORS allowlist and CLI verification page on that same origin.
  const webUrl = `http://localhost:${webPort}`;
  const serverStorage = !!options["server-storage"];
  const home = options["data-home"] ?? path.join(repo, serverStorage ? ".data/server-editions" : ".data/editions");
  if (!home.trim()) throw new Error("Empty data home");
  const root = path.resolve(home, id);
  const connection = path.join(root, "connection.json");
  const clientEnv = {
    AIM_EDITION_ID: id,
    SAG_EDITION_FILE: file,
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
    id, root, webPort, apiPort, dshPort, apiUrl, webUrl, clientEnv, profile,
    desktop: !!options.desktop,
    apiEnv: {
      ...clientEnv,
      PYTHON_DOTENV_DISABLED: "1",
      // Only the API reads this edition's .env. Never copy server credentials into the public plan.
      SAG_EDITION_SERVER_STORAGE: String(serverStorage),
      ...(serverStorage ? {} : { SAG_DATABASE_URL: "sqlite+aiosqlite:///./sag.db" }),
      SAG_DATA_DIR: path.join(root, "engine"),
      SAG_UPLOAD_DIR: path.join(root, "uploads"),
      SAG_DSH_LOCAL_DISCOVERY: "false",
      SAG_CORS_ORIGINS: webUrl,
      ...(windows && options.desktop ? {
        SAG_DESKTOP_PROFILE: "aim",
        SAG_DESKTOP_MINERU_PERMISSION: path.join(root, "desktop/mineru-loopback-port"),
      } : {}),
    },
    webEnv: {
      NEXT_PUBLIC_API_BASE: apiUrl, NEXT_PUBLIC_AIM_EDITION: id, SAG_EDITION_FILE: file,
      ...(options.desktop ? { SAG_DESKTOP_BUILD: "true", NEXT_PUBLIC_ENABLE_WINDOW_SCALING: "false" } : {}),
    },
  };
}

export function childEnv(values, inherited = process.env) {
  const env = Object.fromEntries(Object.entries(inherited).filter(
    ([key]) => !/^(SAG_|AIM_|DSH_|KG_|NEXT_PUBLIC_|PYTHONPATH$|NODE_ENV$|ELECTRON_RUN_AS_NODE$)/i.test(key)
      && !/^(OPENAI_|ANTHROPIC_|DEEPSEEK_|DASHSCOPE_|GEMINI_|AZURE_OPENAI_|OLLAMA_)/i.test(key),
  ));
  return { ...env, ...values };
}

function checkPort(number) {
  return new Promise((resolve, reject) => {
    const server = createServer();
    server.once("error", error => reject(error.code === "EADDRINUSE"
      ? new Error(`Port ${number} is in use. Choose another --api-port, --web-port or --dsh-port.`) : error));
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
  // Editors and Git may replace a route between readdir and copyFile. Coalesce
  // the burst and keep the API alive if a file disappears mid-copy.
  let timer;
  function schedule(attempt = 0) {
    clearTimeout(timer);
    timer = setTimeout(() => {
      try { sync(); }
      catch (error) {
        if (attempt < 3 && ["ENOENT", "EBUSY", "EPERM"].includes(error.code)) schedule(attempt + 1);
        else console.warn("Could not refresh Web routes:", error.message);
      }
    }, 120).unref();
  }
  watch(source, { recursive: true, persistent: false }, () => schedule())
    .on("error", error => console.warn("Web route watcher stopped:", error.message));
}

function prepareWeb({ id, webPort }) {
  // Next writes next-env.d.ts and tsconfig.json as well as its cache. Keep these
  // per edition and link source directories so edits still hot-reload.
  // Match apps/web's depth so next.config.mjs loads the same profile reader.
  const dir = path.join(repo, "output", `web-${id}-${webPort}`);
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

function npmScript(cwd, script, values) {
  // Script names are fixed here, never taken from the command line.
  const result = spawnSync(windows ? "cmd.exe" : "npm", windows ? ["/d", "/c", "npm", "run", script] : ["run", script], {
    cwd, env: childEnv(values), stdio: "inherit", windowsHide: true,
  });
  if (result.error) throw result.error;
  if (result.status !== 0) throw new Error(`Failed to run ${script} in ${cwd}`);
}

function buildExclusive(build) {
  // Next and PyInstaller both use shared intermediate files across editions.
  const dir = path.join(repo, "output/editions");
  localDirectory(dir);
  const lock = path.join(dir, ".build.lock");
  const lockOwner = () => {
    try { return readFileSync(lock, "utf8").trim(); }
    catch (error) { if (error.code !== "ENOENT") throw error; }
  };
  try {
    writeFileSync(lock, String(process.pid), { flag: "wx" });
  } catch (error) {
    if (error.code === "EEXIST") {
      const owner = lockOwner();
      throw new Error(`Edition build lock ${lock} (PID ${/^\d+$/.test(owner) ? owner : "unknown"}). `
        + "Run builds in sequence. Remove this lock only after confirming the build and its child processes have exited.");
    }
    throw error;
  }
  try { build(); }
  finally { if (lockOwner() === String(process.pid)) unlinkSync(lock); }
}

function desktopNeedsBuild() {
  const source = path.join(desktop, "src");
  const entry = path.join(desktop, "dist/main.js");
  if (!existsSync(entry) || !existsSync(path.join(desktop, "dist/edition.js"))) return true;
  const built = lstatSync(entry).mtimeMs;
  return [path.join(desktop, "tsconfig.json"), ...readdirSync(source, { recursive: true })
    .filter(file => file.endsWith(".ts")).map(file => path.join(source, file))]
    .some(file => lstatSync(file).mtimeMs > built);
}

// Only an existing, explicitly configured library can opt into local inference.
// Never forward its .env or provider keys to the Web, plugins or model server.
export function localModels(plan) {
  const file = path.join(plan.root, ".env");
  if (!existsSync(file)) return [];
  const marker = path.join(plan.root, ".edition");
  if ([file, marker].some(p => !existsSync(p) || path.relative(p, realpathSync(p)) ||
      !lstatSync(p).isFile() || lstatSync(p).nlink !== 1) || readFileSync(marker, "utf8").trim() !== plan.id) {
    throw new Error("Expected a private configuration for the selected edition");
  }
  const config = parseEnv(readFileSync(file, "utf8"));
  const servers = [];
  for (const role of ["EMBEDDING", "LLM"]) {
    const models = config["AIM_OLLAMA_" + role + "_DIR"];
    if (!models) continue;
    const match = /^http:\/\/127\.0\.0\.1:(\d+)\/v1\/?$/.exec(config["SAG_" + role + "_BASE_URL"]);
    if (!match || !path.isAbsolute(models) || !existsSync(path.join(models, "manifests"))) {
      throw new Error("Expected a local Ollama model directory and loopback URL for " + role);
    }
    const number = port(match[1]);
    if ([plan.apiPort, plan.webPort, plan.dshPort, ...servers.map(s => s.port)].includes(number)) {
      throw new Error("The local model servers require dedicated ports");
    }
    servers.push({ port: number, env: {
      OLLAMA_HOST: host + ":" + number, OLLAMA_MODELS: models,
      OLLAMA_NO_CLOUD: "1", OLLAMA_NOPRUNE: "1", OLLAMA_CONTEXT_LENGTH: role === "LLM" ? "12288" : "2048",
      OLLAMA_NUM_PARALLEL: "1", OLLAMA_MAX_LOADED_MODELS: "1", OLLAMA_KEEP_ALIVE: "30m",
      OLLAMA_FLASH_ATTENTION: "1", OLLAMA_KV_CACHE_TYPE: "q8_0",
    } });
  }
  return servers;
}

async function dev(plan) {
  const python = path.join(api, ".venv", windows ? "Scripts/python.exe" : "bin/python");
  const next = path.join(web, "node_modules/next/dist/bin/next");
  for (const number of [plan.apiPort, plan.webPort, plan.dshPort].filter(Boolean)) await checkPort(number);
  if (!existsSync(python) || !existsSync(next)) throw new Error("Install API and Web dependencies first (docs/quickstart.md)");
  let electron;
  if (plan.desktop) {
    electron = createRequire(path.join(desktop, "package.json"))("electron");
    if (desktopNeedsBuild()) buildExclusive(() => npmScript(desktop, "build", {}));
  }
  prepareRoot(plan.root);
  const models = localModels(plan);
  for (const model of models) await checkPort(model.port);

  const children = [];
  const control = randomBytes(32).toString("hex");
  let backend;
  let verified = false;
  let stopping = false;
  const interruptDrain = new AbortController();
  let terminating = false;
  function terminateChildren() {
    const signal = terminating ? "SIGKILL" : "SIGTERM";
    terminating = true;
    for (const child of children.toReversed()) {
      if (!child.pid || child.exitCode !== null || child.signalCode) continue;
      if (windows) {
        spawnSync("taskkill", ["/pid", String(child.pid), "/t", "/f"], { windowsHide: true });
      } else {
        try { process.kill(-child.pid, signal); }
        catch (error) { if (error.code !== "ESRCH") child.kill(signal); }
      }
    }
  }
  async function stop(code = 0) {
    if (stopping) return;
    stopping = true;
    process.exitCode = code;
    // Let Uvicorn drain uploads, release the edition lock and close the DB before
    // terminating the local inference processes on which background jobs depend.
    if (verified && backend.exitCode === null && !backend.signalCode) {
      await fetch(`${plan.apiUrl}/_desktop/shutdown`, {
        method: "POST", headers: { "x-sag-desktop-token": control },
        redirect: "error", signal: AbortSignal.any([interruptDrain.signal, AbortSignal.timeout(3000)]),
      }).catch(() => null);
      const deadline = Date.now() + 30_000;
      while (!terminating && backend.exitCode === null && !backend.signalCode && Date.now() < deadline) await delay(100);
    }
    if (!terminating) terminateChildren();
    // A parent using child_process.fork can keep its IPC channel open after
    // Electron has closed. The launcher owns no more work at that point.
    process.channel?.unref();
  }
  function start(command, args, cwd, env, optional = false) {
    const child = spawn(command, args, {
      cwd, env: childEnv(env), stdio: "inherit", detached: !windows, windowsHide: true,
    });
    children.push(child);
    child.once("error", error => { console.error(error.message); if (!optional) void stop(1); });
    child.once("exit", code => {
      if (stopping) return;
      if (optional || (command === electron && code !== 0)) {
        console.warn(`[${plan.id}] ${path.basename(command)} stopped. Web and API remain available.`);
      } else void stop(code ?? 1);
    });
    return child;
  }
  // Detached process groups will outlive us if a second interrupt exits the
  // launcher during the API drain. Keep handling signals through child exit.
  function interrupt() {
    if (!stopping) return void stop();
    interruptDrain.abort();
    if (!windows && !terminating) setTimeout(terminateChildren, 2000).unref();
    terminateChildren();
  }
  process.on("SIGINT", interrupt);
  process.on("SIGTERM", interrupt);
  if (process.send) process.once("disconnect", () => stop());
  try {
    for (const model of models) start("ollama", ["serve"], repo, model.env);
    backend = start(python, ["-I", "-B", "-X", "utf8", "-m", "sag_api.desktop"], plan.root, {
      ...plan.apiEnv, SAG_DESKTOP_HOST: host, SAG_DESKTOP_CONTROL_TOKEN: control,
    });
    // First start can create several dozen tables and indexes on a remote server.
    const deadline = Date.now() + (plan.apiEnv.SAG_EDITION_SERVER_STORAGE === "true" ? 600_000 : 120_000);
    while (!stopping) {
      const response = await fetch(`${plan.apiUrl}/api/v1/system/health`, {
        redirect: "error", signal: AbortSignal.timeout(1500),
      }).catch(() => null);
      if (response?.ok) {
        const health = await response.json();
        if (health.status !== "ok" || health.edition !== plan.id ||
            JSON.stringify(health.features) !== JSON.stringify(plan.profile.features)) {
          throw new Error("API edition mismatch");
        }
        const connection = JSON.parse(readFileSync(plan.clientEnv.SAG_DSH_CONNECTION_FILE, "utf8"));
        if (!health.instanceId || health.instanceId !== connection.instanceId) {
          throw new Error("API library mismatch");
        }
        verified = true;
        break;
      }
      if (Date.now() > deadline) throw new Error("Edition API startup timed out");
      await delay(300);
    }
    if (stopping) return;
    start(process.execPath, [next, "dev", "--hostname", host, "--port", String(plan.webPort)],
      prepareWeb(plan), plan.webEnv);
    console.log(`[${plan.id}] Web ${plan.webUrl} | API ${plan.apiUrl} | Data ${plan.root}`);
    if (plan.dshPort) {
      start(process.execPath, [path.join(brand, "scripts/edition.mjs"), "--port", String(plan.dshPort)],
        brand, plan.clientEnv, true);
      console.log(`[${plan.id}] DSH port ${plan.dshPort} | Open the local sign-in link printed by DSH below.`);
    }
    if (electron) {
      start(electron, [desktop], desktop, {
        ...plan.apiEnv, ...plan.webEnv, SAG_DESKTOP_DEV_WEB_URL: plan.webUrl, SAG_DESKTOP_CONTROL_TOKEN: control,
      });
    }
  } catch (error) {
    await stop(1);
    throw error;
  }
}

const clients = {
  aimkb: "integrations/aimkb-cli/dist/cli.js",
  "dsh-kg": "integrations/dsh-kg/packages/dsh-kg/lib/cli.js",
};

function runClient(plan, command, args) {
  const entry = path.join(repo, clients[command]);
  if (!existsSync(entry)) throw new Error(`Build ${command} first (docs/quickstart.md)`);
  if (!existsSync(plan.clientEnv.SAG_DSH_CONNECTION_FILE)) throw new Error(`Start edition ${plan.id} first`);
  const result = spawnSync(process.execPath, [entry, ...args], {
    env: childEnv(plan.clientEnv), stdio: "inherit", windowsHide: true,
  });
  if (result.error) throw result.error;
  process.exitCode = result.status ?? 1;
}

// import.meta.main is unavailable in some supported Node 22 and 24 releases.
if (import.meta.main ?? (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url))) {
  try {
    const args = process.argv.slice(2);
    const separator = args.indexOf("--");
    const { positionals, values } = parseArgs({
      args: separator < 0 ? args : args.slice(0, separator),
      allowPositionals: true,
      options: {
        "web-port": { type: "string" }, "api-port": { type: "string" }, "data-home": { type: "string" },
        "server-storage": { type: "boolean" },
        "desktop": { type: "boolean" }, "dsh": { type: "boolean" }, "dsh-port": { type: "string" },
      },
    });
    const [command, id] = positionals;
    const client = Object.hasOwn(clients, command);
    if (positionals.length !== 2 || (!client && (!["dev", "env", "build"].includes(command) || separator >= 0)) ||
        (values["dsh-port"] && (command !== "dev" || !values.dsh)) ||
        ((client || command === "env") && (values.desktop || values.dsh))) {
      throw new Error("Usage: node scripts/edition.mjs <dev|build|env|aimkb|dsh-kg> <id> [--desktop] [--dsh] [--server-storage] [--web-port N] [--api-port N] [--dsh-port N] [--data-home DIR] [-- CLIENT_ARGS]");
    }
    const plan = editionPlan(id, values);
    if (client) runClient(plan, command, separator < 0 ? [] : args.slice(separator + 1));
    else if (command === "env") console.log(JSON.stringify(plan.clientEnv, null, 2));
    else if (command === "build") {
      const env = { ...plan.webEnv, AIM_EDITION_ID: id, SAG_DESKTOP_API_PORT: String(plan.apiPort) };
      buildExclusive(() => {
        if (values.desktop) npmScript(desktop, windows ? "dist:win" : "package:dir", env);
        else if (!values.dsh) npmScript(web, "build", env);
        if (values.dsh) npmScript(brand, "pack", env);
      });
    }
    else await dev(plan);
  } catch (error) {
    console.error(error.message);
    process.exitCode = 1;
  }
}
