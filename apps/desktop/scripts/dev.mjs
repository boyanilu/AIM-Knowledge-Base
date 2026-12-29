import { mkdir } from "node:fs/promises";
import { createRequire } from "node:module";
import { spawn, spawnSync } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

if (process.env.SAG_EDITION_FILE !== undefined || process.env.AIM_EDITION_ID !== undefined) {
  throw new Error("Use node scripts/edition.mjs dev <id> --desktop from the repository root.");
}

const require = createRequire(import.meta.url);
const desktopRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const webRoot = path.resolve(desktopRoot, "../web");
const apiRoot = path.resolve(desktopRoot, "../api");
const windows = process.platform === "win32";
const { resolveApiPort } = require("../dist/runtime-ports.js");
const { desktopApiEnvironment, windowsProfileEnvironment } = require("../dist/runtime-policy.js");
// A running Web instance may have a different brand, database and model defaults.
const webPort = windows ? await resolveApiPort("127.0.0.1", 32101, 0) : 3000;
const apiPort = windows ? await resolveApiPort("127.0.0.1", 8000, webPort) : 8000;
const apiBase = `http://127.0.0.1:${apiPort}`;
const apiUrl = `${apiBase}/api/v1/system/health`;
const webUrl = `http://127.0.0.1:${webPort}`;
const children = [];
let stopping = false;

async function reachable(url) {
  try {
    const response = await fetch(url, { cache: "no-store" });
    return response.ok;
  } catch {
    return false;
  }
}

async function waitFor(url, timeoutMs = 60_000) {
  const startedAt = Date.now();
  while (Date.now() - startedAt < timeoutMs) {
    if (await reachable(url)) return;
    await new Promise((resolve) => setTimeout(resolve, 200));
  }
  throw new Error(`Timed out waiting for ${url}`);
}

function start(name, command, args, options) {
  const child = spawn(command, args, {
    ...options,
    stdio: "inherit",
    shell: windows && command === "npm",
    windowsHide: true,
    detached: process.platform !== "win32",
  });
  children.push({ name, child });
  child.once("error", (error) => {
    console.error(name, error);
    stopAll(1);
  });
  child.once("exit", (code) => {
    if (!stopping && name !== "Electron") {
      console.error(`${name} exited with code ${code}`);
      stopAll(code || 1);
    }
  });
  return child;
}

function stopChild(child) {
  if (!child.pid || child.killed || child.exitCode !== null) return;
  if (process.platform === "win32") {
    spawnSync("taskkill", ["/pid", String(child.pid), "/t", "/f"], {
      stdio: "ignore",
    });
    return;
  }
  try {
    process.kill(-child.pid, "SIGTERM");
  } catch {
    child.kill("SIGTERM");
  }
}

function stopAll(exitCode = 0) {
  if (stopping) return;
  stopping = true;
  for (const { child } of children.reverse()) stopChild(child);
  process.exit(exitCode);
}

process.once("SIGINT", () => stopAll(0));
process.once("SIGTERM", () => stopAll(0));

if (windows || !(await reachable(apiUrl))) {
  const python = path.join(
    apiRoot,
    ".venv",
    process.platform === "win32" ? "Scripts/python.exe" : "bin/python",
  );
  const profile = windows ? path.join(process.env.APPDATA, "AIM Knowledge Base Development") : apiRoot;
  if (windows) await mkdir(profile, { recursive: true });
  start(
    "API",
    python,
    windows ? ["-m", "sag_api.desktop"] : [
      "-m",
      "uvicorn",
      "sag_api.main:app",
      "--host",
      "127.0.0.1",
      "--port",
      "8000",
    ],
    { cwd: profile, env: {
      ...process.env, SAG_ENVIRONMENT: "dev",
      ...(windows && {
        ...windowsProfileEnvironment(profile),
        ...desktopApiEnvironment("127.0.0.1", apiPort),
        SAG_CORS_ORIGINS: webUrl,
      }),
    } },
  );
}

if (windows || !(await reachable(webUrl))) {
  const args = windows ? ["--", "--hostname", "127.0.0.1", "--port", String(webPort)] : [];
  start("Web", "npm", ["run", "dev", ...args], {
    cwd: webRoot,
    env: {
      ...process.env,
      ...(windows && { SAG_DESKTOP_BUILD: "true" }),
      NEXT_PUBLIC_API_BASE: apiBase,
      NEXT_PUBLIC_ENABLE_WINDOW_SCALING: "false",
    },
  });
}

try {
  await Promise.all([waitFor(apiUrl), waitFor(webUrl)]);
} catch (error) {
  console.error(error);
  stopAll(1);
}

const electronPath = require("electron");
const electron = start("Electron", electronPath, [desktopRoot], {
  cwd: desktopRoot,
  env: {
    ...process.env,
    SAG_DESKTOP_DEV_WEB_URL: webUrl,
    SAG_DESKTOP_API_PORT: String(apiPort),
  },
});
electron.once("exit", (code) => stopAll(code ?? 0));
