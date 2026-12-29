import { execFile } from "node:child_process";
import { once } from "node:events";
import { mkdtemp, rm, rmdir, unlink, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { promisify } from "node:util";
import { cli } from "./entry.mjs";

const exec = promisify(execFile);

// Explicit profiles use their own keychain entry, never the static test token.
const moduleUrl = code => "data:text/javascript," + encodeURIComponent(code);
const keyring = moduleUrl("export class Entry { getPassword() { return 'mock-sag-only'; } }");
const loader = moduleUrl("export async function resolve(s,c,n) {return s === '@napi-rs/keyring' ?" +
  "{shortCircuit:true,url:" + JSON.stringify(keyring) + "} : n(s,c);}");
const keychain = moduleUrl("import {register} from 'node:module';register(" + JSON.stringify(loader) + ");");

// Run the compiled CLI against a test-only API, without the user's profile.
export async function mockSag(t, respond, {
  basePath = "", profile, offline = false, nodeArgs = [], journal = false, files = [],
  childTimeoutMs = journal ? 45_000 : 15_000,
} = {}) {
  const requests = [];
  const server = createServer(async (req, res) => {
    let bodyData;
    try {
      if (req.headers["content-type"]?.startsWith("multipart/form-data;")) {
        bodyData = await new Response(req, { headers: req.headers }).formData();
      } else {
        const chunks = [];
        for await (const chunk of req) chunks.push(chunk);
        const text = Buffer.concat(chunks).toString("utf8");
        bodyData = text ? JSON.parse(text) : null;
      }
    } catch {
      res.writeHead(400).end();
      return;
    }
    const request = { method: req.method, path: req.url, body: bodyData };
    if (req.headers["idempotency-key"]) request.operationKey = req.headers["idempotency-key"];
    requests.push(request);
    const authenticated = req.headers.authorization === "Bearer mock-sag-only";
    const { status = 200, body, headers, stall, stream } = await respond(request, authenticated);
    res.writeHead(status, { "Content-Type": "application/json", ...headers });
    if (stream) return stream(res);
    if (stall) {
      res.write("{"); // Send headers, leave the body pending until the client aborts.
      return;
    }
    res.end(Buffer.isBuffer(body) ? body : JSON.stringify(body));
  });
  const close = () => new Promise((resolve) => server.close(resolve));
  // Windows can allocate ports below 10081. Node fetch rejects these even on loopback.
  // Rebind the mock before launching the CLI, never retry a business request.
  const blocked = new Set([
    1719, 1720, 1723, 2049, 3659, 4045, 4190, 5060, 5061, 6000, 6566,
    6665, 6666, 6667, 6668, 6669, 6679, 6697, 10080,
  ]);
  for (let attempt = 0; ; attempt++) {
    server.listen(0, "127.0.0.1");
    await once(server, "listening");
    const { port } = server.address();
    if (port >= 1024 && !blocked.has(port)) break;
    await close();
    if (attempt >= 15) throw new Error("Cannot allocate a fetch-compatible mock port");
  }
  const origin = "http://127.0.0.1:" + server.address().port;
  if (offline) await close();
  else t.after(close);

  const home = await mkdtemp(join(tmpdir(), "aimkb-cli-test-"));
  const config = join(home, "config.yaml");
  if (profile) {
    await writeFile(config, JSON.stringify({
      version: 2, currentProfile: "mock",
      profiles: { mock: { url: origin, credentialRef: "sag-cli/mock", ...profile } },
    }));
  }
  t.after(async () => {
    // Remove only expected files so rmdir still detects unexpected artifacts.
    for (const file of files) await rm(join(home, file), { force: true });
    if (profile) await unlink(config);
    if (journal) {
      await rm(join(home, "personal-operations.json"), { force: true });
      await rmdir(join(home, ".personal-locks")).catch(error => { if (error.code !== "ENOENT") throw error; });
    }
    for (const name of [".sag-cli-credential-locks/.personal-locks", ".sag-cli-credential-locks"]) {
      await rmdir(join(home, name)).catch(error => { if (error.code !== "ENOENT") throw error; });
    }
    // Windows PowerShell can create empty directories while checking ACLs.
    if (process.platform === "win32") {
      for (const name of ["AppData/Roaming", "AppData"]) {
        await rmdir(join(home, name)).catch(error => { if (error.code !== "ENOENT") throw error; });
      }
    }
    await rmdir(home);
  });
  const env = Object.fromEntries(
    Object.entries(process.env).filter(([name]) =>
      /^(PATHEXT|SYSTEMROOT|WINDIR|COMSPEC|TEMP|TMP)$/i.test(name),
    ),
  );
  Object.assign(env, {
    ...(process.versions.electron ? { ELECTRON_RUN_AS_NODE: "1" } : {}),
    // File sessions and operation journals verify Windows ACLs.
    PATH: journal && process.platform === "win32"
      ? join(process.env.SystemRoot, "System32", "WindowsPowerShell", "v1.0") : home,
    HOME: home, USERPROFILE: home, APPDATA: home, LOCALAPPDATA: home,
    SAG_CLI_CONFIG: config,
    ...(profile ? {} : { SAG_URL: origin + basePath }),
    SAG_TOKEN: "mock-sag-only",
    NO_COLOR: "1",
  });

  async function run(...args) {
    try {
      const named = profile && args.some(arg => /^--profile(?:=|$)/u.test(arg));
      const preload = named ? ["--import", keychain] : [];
      const result = await exec(process.execPath, [...preload, ...nodeArgs, cli, ...args], {
        env: named ? { ...env, SAG_TOKEN: undefined } : env, cwd: home, windowsHide: true, timeout: childTimeoutMs,
      });
      return { code: 0, ...result };
    } catch (error) {
      if (!Number.isInteger(error.code) || error.killed) throw error;
      return { code: error.code, stdout: error.stdout, stderr: error.stderr };
    }
  }
  return { requests, run, origin, home, env };
}
