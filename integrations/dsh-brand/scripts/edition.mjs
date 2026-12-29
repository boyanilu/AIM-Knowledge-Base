/** Boot the host's web profile only inside the API's selected local edition. */
import { execFileSync, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { existsSync, mkdirSync, readFileSync, realpathSync, writeFileSync } from "node:fs";
import { basename, dirname, isAbsolute, join, relative } from "node:path";
import { parseArgs } from "node:util";
import { packEdition } from "./pack.mjs";

function readJson(file) {
  return JSON.parse(readFileSync(file, "utf8"));
}

// Older archives share the same package version but do not pin connections.
export function checkKnowledgeArchive(file) {
  const result = existsSync(file) && spawnSync("tar", [
    "-xOf", basename(file), "package/lib/connection/discovery.js", "package/lib/tools/pcd.js",
  ], { cwd: dirname(file), encoding: "utf8", windowsHide: true });
  if (result?.error?.code === "ENOENT") throw new Error("Install tar to verify the KG plugin archive");
  if (!result || result.status !== 0 || !["SAG_EDITION_FILE", "instanceId", "kg_search_pcd"]
      .every(marker => result.stdout.includes(marker))) {
    throw new Error("Missing or incompatible KG plugin. Run pnpm --dir integrations/dsh-kg run pack");
  }
}

export function editionHome(env) {
  const { AIM_EDITION_ID: id, DSH_HOME: home, SAG_DSH_CONNECTION_FILE: file } = env;
  if (!id || !home || !isAbsolute(home) || file !== env.KG_DSH_CONNECTION_FILE ||
      file !== join(dirname(home), "connection.json") || basename(home) !== "dsh" ||
      basename(dirname(home)) !== id || !existsSync(file) ||
      readFileSync(join(dirname(home), ".edition"), "utf8").trim() !== id) {
    throw new Error("Start the matching edition API before DSH");
  }
  for (const dir of [home, join(home, "local-packages"), join(home, "profiles"), join(home, "profiles", "web")]) {
    if (existsSync(dir) && relative(realpathSync(dir), dir)) throw new Error("Redirected DSH directory");
  }
  return home;
}

function dsh(home, args) {
  // Windows may provide a .cmd shim or an .exe. Only fixed words, numeric ports and
  // generated filenames are passed to it, never customer names or paths.
  const windows = process.platform === "win32";
  // DSH reads inherited provider settings before the selected home's .env.
  const env = { ...process.env, NoDefaultCurrentDirectoryInExePath: "1" };
  for (const key of Object.keys(env)) if (/^DEEPSEEK_/i.test(key)) delete env[key];
  execFileSync(windows ? "cmd.exe" : "dsh", windows ? ["/d", "/c", "dsh", ...args] : args,
    { cwd: home, stdio: "inherit", windowsHide: true, env });
}

function install(home, brand, kg) {
  const profile = join(home, "profiles", "web");
  const manifest = join(profile, "package.json");
  const current = existsSync(manifest) ? readJson(manifest) : {};
  mkdirSync(join(home, "local-packages"), { recursive: true });
  const updates = [];
  for (const [name, archive] of [["dsh-brand", brand], ["dsh-kg", kg]]) {
    // A stable path matters for pnpm's file: dependencies. Include a digest
    // so changing an icon or code without bumping the version refreshes it.
    const bytes = readFileSync(archive);
    const hash = createHash("sha256").update(bytes).digest("hex").slice(0, 20);
    const filename = name + "-" + hash + ".tgz";
    const path = join(home, "local-packages", filename);
    if (!existsSync(path)) writeFileSync(path, bytes, { flag: "wx" });
    else if (!readFileSync(path).equals(bytes)) throw new Error("Modified DSH archive: " + filename);
    const key = "@aimlab/" + name;
    if (!current.dependencies?.[key]?.endsWith("/" + filename) ||
        !current.dsh?.profile?.bundles?.includes(key) ||
        !existsSync(join(profile, "node_modules", key, "package.json"))) {
      updates.push("./local-packages/" + filename);
    }
  }
  if (updates.length) dsh(home, ["plugin", "--profile", "web", "add", "--ignore-scripts", ...updates]);
}

if (import.meta.main) {
  const { values: { port } } = parseArgs({ options: { port: { type: "string" } } });
  if (!/^[1-9]\d{0,4}$/.test(port) || Number(port) > 65535) throw new Error("Invalid DSH port");
  const home = editionHome(process.env);
  const kgRoot = join(import.meta.dirname, "../../dsh-kg");
  const { version } = readJson(join(kgRoot, "packages/dsh-kg/package.json"));
  const kg = join(kgRoot, "artifacts", "aimlab-dsh-kg-" + version + ".tgz");
  checkKnowledgeArchive(kg);
  const brand = packEdition(process.env.SAG_EDITION_FILE, process.env.AIM_EDITION_ID);
  install(home, brand, kg);
  dsh(home, ["--profile", "web", "--host", "127.0.0.1", "--port", port, "--no-open"]);
}
