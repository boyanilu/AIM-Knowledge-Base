/** Boot the host's web profile only inside the API's selected local edition. */
import { execFileSync, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import { existsSync, mkdirSync, readFileSync, realpathSync, writeFileSync } from "node:fs";
import { createRequire } from "node:module";
import { basename, dirname, isAbsolute, join, relative } from "node:path";
import { parseArgs } from "node:util";
import { brandName, packEdition } from "./pack.mjs";

const kgRoot = join(import.meta.dirname, "../../dsh-kg");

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

// Keep the legacy package and other editions installed. DSH uses the ordered
// bundle list for activation and locks package.json during profile changes.
export async function selectEditionPlugins(profile, id) {
  const manifest = join(profile, "package.json");
  const selected = brandName(id);
  const require = createRequire(join(kgRoot, "packages/dsh-kg/package.json"));
  const { withFileLock, writeFileAtomic } = require("@deepseek-ai/dsh-atomic-write");
  await withFileLock(manifest, async () => {
    const installed = readJson(manifest);
    const { bundles } = installed.dsh.profile;
    const next = bundles.filter(name => name === selected ||
      (name !== "@aim-lab/dsh-brand" && !/^@aimlab\/dsh-brand(?:-[a-z][a-z0-9-]{0,31})?$/.test(name)));
    for (const name of [selected, "@aimlab/dsh-kg"]) {
      if (!installed.dependencies?.[name]) throw new Error("Missing DSH package: " + name);
      if (!next.includes(name)) next.push(name);
    }
    if (JSON.stringify(next) === JSON.stringify(bundles)) return;
    installed.dsh.profile.bundles = next;
    await writeFileAtomic(manifest, JSON.stringify(installed, null, 2) + "\n", { mode: 0o600 });
  });
}

async function install(home, brand, kg, id) {
  const profile = join(home, "profiles", "web");
  const manifest = join(profile, "package.json");
  const current = existsSync(manifest) ? readJson(manifest) : {};
  mkdirSync(join(home, "local-packages"), { recursive: true });
  const updates = [];
  for (const [key, archive] of [[brandName(id), brand], ["@aimlab/dsh-kg", kg]]) {
    // A stable path matters for pnpm's file: dependencies. Include a digest
    // so changing an icon or code without bumping the version refreshes it.
    const bytes = readFileSync(archive);
    const hash = createHash("sha256").update(bytes).digest("hex").slice(0, 20);
    const filename = basename(key) + "-" + hash + ".tgz";
    const path = join(home, "local-packages", filename);
    if (!existsSync(path)) writeFileSync(path, bytes, { flag: "wx" });
    else if (!readFileSync(path).equals(bytes)) throw new Error("Modified DSH archive: " + filename);
    if (!current.dependencies?.[key]?.endsWith("/" + filename) ||
        !existsSync(join(profile, "node_modules", key, "package.json"))) {
      updates.push("./local-packages/" + filename);
    }
  }
  if (updates.length) dsh(home, ["plugin", "--profile", "web", "add", "--ignore-scripts", ...updates]);

  await selectEditionPlugins(profile, id);
}

if (import.meta.main) {
  const { values: { port } } = parseArgs({ options: { port: { type: "string" } } });
  if (!/^[1-9]\d{0,4}$/.test(port) || Number(port) > 65535) throw new Error("Invalid DSH port");
  const home = editionHome(process.env);
  const { version } = readJson(join(kgRoot, "packages/dsh-kg/package.json"));
  const kg = join(kgRoot, "artifacts", "aimlab-dsh-kg-" + version + ".tgz");
  checkKnowledgeArchive(kg);
  const brand = packEdition(process.env.SAG_EDITION_FILE, process.env.AIM_EDITION_ID);
  await install(home, brand, kg, process.env.AIM_EDITION_ID);
  dsh(home, ["--profile", "web", "--host", "127.0.0.1", "--port", port, "--no-open"]);
}
