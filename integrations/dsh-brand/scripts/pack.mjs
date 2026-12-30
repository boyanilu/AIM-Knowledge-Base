import { execFileSync, execSync } from "node:child_process";
import { copyFileSync, existsSync, mkdirSync, mkdtempDisposableSync, readFileSync, renameSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import editionProfile from "../../../scripts/edition-profile.cjs";

const root = dirname(import.meta.dirname);
const manifest = JSON.parse(readFileSync(join(root, "package.json"), "utf8"));

export function brandName(id) {
  return manifest.name + "-" + id;
}

/** Only the selected public fields and image go into the self-contained browser bundle. */
export function stageBrand(dir, file, expectedId) {
  const { id, agent, slogan } = editionProfile.readEditionProfile(file, expectedId);
  const name = brandName(id);
  const icon = join(dirname(file), "icon.png");
  const image = readFileSync(existsSync(icon) ? icon : join(root, "icon.png"));
  const values = {
    EMBLEM: "data:image/png;base64," + image.toString("base64"),
    AGENT: agent,
    SLOGAN: slogan,
    MARK_LABEL: agent + "标识",
  };
  const source = readFileSync(join(root, "client.js"), "utf8").replace(manifest.name, name);
  const client = source.replace(/^    const (EMBLEM|AGENT|SLOGAN|MARK_LABEL) = .*;$/gm,
    (_, key) => "    const " + key + " = " + JSON.stringify(values[key]) + ";");

  mkdirSync(join(dir, "locale"));
  for (const filename of ["index.js", "LICENSE"]) {
    copyFileSync(join(root, filename), join(dir, filename));
  }
  const patch = readFileSync(join(root, "cordis.patch.yml"), "utf8")
    .replace("id: dsh-brand", "id: dsh-brand-" + id)
    .replace(manifest.name, name);
  writeFileSync(join(dir, "cordis.patch.yml"), patch);
  writeFileSync(join(dir, "client.js"), client);
  writeFileSync(join(dir, "icon.png"), image);
  writeFileSync(join(dir, "README.md"), "# " + agent + "\n\n" + slogan + "\n");
  writeFileSync(join(dir, "package.json"), JSON.stringify({
    ...manifest, name, description: agent + " · " + slogan, scripts: undefined,
  }, null, 2));
  for (const locale of ["zh", "en"]) {
    const path = join("locale", locale + ".json");
    const data = JSON.parse(readFileSync(join(root, path), "utf8"));
    data.meta.title = agent + (locale === "zh" ? "界面" : " interface") + " · " + id;
    writeFileSync(join(dir, path), JSON.stringify(data, null, 2));
  }
  return id;
}

export function verifyBrand(dir, file) {
  for (const script of ["check.mjs", "test-client.mjs"]) {
    execFileSync(process.execPath, [join(import.meta.dirname, script), dir, file], { stdio: "inherit" });
  }
}

export function packEdition(file, expectedId) {
  mkdirSync(join(root, "artifacts"), { recursive: true });
  using stage = mkdtempDisposableSync(join(root, "artifacts", ".stage-"));
  const id = stageBrand(stage.path, file, expectedId);
  verifyBrand(stage.path, file);
  execSync("npm pack --ignore-scripts --silent", { cwd: stage.path, stdio: "inherit" });
  const archive = brandName(id).slice(1).replace("/", "-") + "-" + manifest.version + ".tgz";
  const output = join(root, "artifacts", id);
  mkdirSync(output, { recursive: true });
  renameSync(join(stage.path, archive), join(output, archive));
  return join(output, archive);
}

if (import.meta.main) {
  if (process.env.SAG_EDITION_FILE === undefined && process.env.AIM_EDITION_ID === undefined) {
    mkdirSync(join(root, "artifacts"), { recursive: true });
    execSync("npm pack --pack-destination artifacts", { cwd: root, stdio: "inherit" });
  } else {
    console.log(packEdition(process.env.SAG_EDITION_FILE, process.env.AIM_EDITION_ID));
  }
}
