// Exercise the shipped Next runtime without user data, API or development modules.
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { spawn, spawnSync } from "node:child_process";
import { createReadStream } from "node:fs";
import { lstat, readdir, readFile, readlink } from "node:fs/promises";
import { createServer } from "node:net";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { desktopEdition } from "../dist/edition.js";
import profiles from "../../../scripts/edition-profile.cjs";

const app = process.argv[2] && path.resolve(process.argv[2]);
const windows = process.platform === "win32";
if (!app || (!windows && process.platform !== "darwin")) {
  throw new Error("Pass the win-unpacked directory on Windows or the SAG.app bundle on macOS.");
}
const web = windows ? path.join(app, "resources", "web") : path.join(app, "Contents", "Resources", "web");
const resources = path.dirname(web);
assert.ok((await lstat(path.join(web, "runtime_modules", "next", "package.json"))).isFile());
await assert.rejects(lstat(path.join(web, "node_modules")), { code: "ENOENT" });
const manifest = JSON.parse(await readFile(path.join(resources, "runtime-manifest.json"), "utf8"));
const edition = desktopEdition(true, resources, manifest.edition);
const brand = edition ?? profiles.readDesktopBrand();
const product = manifest.productName ?? (windows ? "AIM Knowledge Base" : "SAG");
const executable = windows ? path.join(app, product + ".exe") : path.join(app, "Contents", "MacOS", product);
if (process.argv.includes("--public")) {
  assert.equal(manifest.edition, undefined, "A GitHub installer must retain the original workspace");
  assert.equal(product, "AIM Knowledge Base");
  await assert.rejects(lstat(path.join(resources, "editions")), { code: "ENOENT" });

  // Electron reads its own ASAR. Check the installed identity and the actual artwork,
  // including assets outside Next.js that the login-page check cannot see.
  const result = spawnSync(executable, ["-p", `JSON.stringify({
    metadata: require("./app.asar/package.json"),
    images: require("node:fs").readdirSync("./app.asar/assets").filter(name => /\\.(png|jpe?g|webp|svg|ico)$/i.test(name))
  })`], { cwd: resources, windowsHide: true, encoding: "utf8", env: { ...process.env, ELECTRON_RUN_AS_NODE: "1" } });
  assert.equal(result.status, 0, result.stderr);
  const { metadata, images } = JSON.parse(result.stdout);
  assert.equal(metadata.aimEdition, undefined);
  assert.equal(metadata.productName, product, "Keep the original Electron user data directory");
  assert.equal(metadata.name, "aim-knowledge-base-desktop");
  assert.equal(metadata.description, brand.web);
  assert.deepEqual(images, ["aim.png"]);

  const updater = await readFile(path.join(resources, "app-update.yml"), "utf8");
  const { repository } = JSON.parse(await readFile(new URL("../release-policy.json", import.meta.url), "utf8"));
  assert.ok(updater.split(/\r?\n/).includes(`url: https://github.com/${repository}/releases/download/desktop-manual-updates`));
}
let iconPath = "/shanghuo-emblem.png";
function verifySignature() {
  if (windows) return;
  const result = spawnSync("codesign", ["--verify", "--deep", "--strict", app], { encoding: "utf8" });
  assert.equal(result.status, 0, result.stderr);
}
async function snapshot(directory, prefix = "") {
  const entries = [];
  for (const name of (await readdir(directory)).sort()) {
    const file = path.join(directory, name);
    const relative = path.join(prefix, name);
    const stat = await lstat(file);
    if (stat.isSymbolicLink()) entries.push([relative, "link", await readlink(file)]);
    else if (stat.isDirectory()) entries.push(...await snapshot(file, relative));
    else {
      const hash = createHash("sha256");
      for await (const chunk of createReadStream(file)) hash.update(chunk);
      entries.push([relative, stat.mode, hash.digest("hex")]);
    }
  }
  return entries;
}
verifySignature();
const checkedRoot = windows ? web : app;
const before = await snapshot(checkedRoot);
const listener = createServer();
await new Promise(resolve => listener.listen(0, "127.0.0.1", resolve));
const port = listener.address().port;
await new Promise(resolve => listener.close(resolve));
const child = spawn(executable, [path.join(web, "server.js")], {
  windowsHide: true,
  cwd: web,
  env: { ...process.env, ELECTRON_RUN_AS_NODE: "1", NODE_PATH: path.join(web, "runtime_modules"),
    HOSTNAME: "127.0.0.1", PORT: String(port) },
  stdio: ["ignore", "pipe", "pipe"],
});
let output = "";
child.stdout.on("data", chunk => { output += chunk; });
child.stderr.on("data", chunk => { output += chunk; });
const exited = new Promise(resolve => child.once("exit", (code, signal) => resolve({ code, signal })));
const origin = `http://127.0.0.1:${port}`;
let imageStatus;
let iconType;
let iconBytes;
try {
  let ready = false;
  for (let attempt = 0; attempt < 200; attempt++) {
    if (child.exitCode !== null || child.signalCode !== null) throw new Error(output);
    try { ready = (await fetch(`${origin}/login`, { signal: AbortSignal.timeout(2000) })).ok; } catch { /* wait for Next startup */ }
    if (ready) break;
    await delay(100);
  }
  assert.equal(ready, true, output);
  for (const locale of ["zh-CN", "en-US"]) {
    const html = await (await fetch(`${origin}/login`, { headers: { "Accept-Language": locale } })).text();
    assert.ok(html.includes(`<html lang="${locale}"`), `Expected the ${locale} login page`);
    assert.ok(html.includes(`<title>${brand.web}</title>`));
    if (!edition) {
      assert.doesNotMatch(html, /商火|火箭|飞机制造|北航|shanghuo|beihang/i);
      assert.ok(html.includes(brand.slogan));
    }
    const iconUrl = /<link rel="icon" href="([^"]+)"/.exec(html)?.[1];
    if (brand.icon) {
      assert.match(iconUrl ?? "", /^\/_next\/static\/media\/[-a-zA-Z0-9_.]+\.png$/);
      iconPath = iconUrl;
    } else assert.equal(iconUrl, iconPath);
    assert.doesNotMatch(html, /AIM Knowledge Base|aim-kb\.png|beihang-emblem|sag-icon/);
  }
  const unusedAssets = ["aim-kb.png", "beihang-emblem.png", "sag-icon.png", "icon.png", "icon.svg"];
  if (brand.icon) unusedAssets.push("shanghuo-emblem.png");
  for (const unused of unusedAssets) {
    assert.equal((await fetch(`${origin}/${unused}`)).status, 404);
  }
  const optimized = await fetch(`${origin}/_next/image?url=${encodeURIComponent(iconPath)}&w=64&q=75`, {
    headers: { Accept: "image/webp" },
    signal: AbortSignal.timeout(10000),
  });
  imageStatus = optimized.status;
  await optimized.arrayBuffer();
  const icon = await fetch(origin + iconPath, { signal: AbortSignal.timeout(10000) });
  assert.equal(icon.status, 200);
  iconType = icon.headers.get("content-type");
  const image = Buffer.from(await icon.arrayBuffer());
  if (brand.icon) assert.ok(image.equals(await readFile(brand.icon)), "Packaged UI must use the selected icon");
  iconBytes = image.byteLength;
} finally {
  child.kill("SIGTERM");
  let timer;
  try {
    await Promise.race([exited, new Promise((_, reject) => {
      timer = setTimeout(() => { child.kill("SIGKILL"); reject(new Error("Packaged Web did not stop")); }, 5000);
    })]);
  } finally { clearTimeout(timer); }
}
const after = await snapshot(checkedRoot);
assert.equal(imageStatus, 404, "Desktop must not run the disk-writing image optimizer");
assert.match(iconType ?? "", /^image\/png/);
assert.ok(iconBytes > 0);
assert.deepEqual(after, before, "Serving packaged images changed app bundle bytes or files");
verifySignature();
console.log(JSON.stringify({ app, imageOptimizerStatus: imageStatus, iconType, iconBytes,
  immutableBundleFiles: before.length, strictSignatureBeforeAndAfter: windows ? "not applicable" : "valid" }));
