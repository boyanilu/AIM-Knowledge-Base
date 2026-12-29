import {
  access,
  cp,
  mkdir,
  readdir,
  readFile,
  readlink,
  realpath,
  rm,
  writeFile,
} from "node:fs/promises";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { createRequire } from "node:module";
import selection from "./edition.cjs";

const desktopRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const repoRoot = path.resolve(desktopRoot, "../..");
const webRoot = path.join(repoRoot, "apps", "web");
const resourcesRoot = path.join(desktopRoot, selection.resources);
const webTarget = path.join(resourcesRoot, "web");
const backendTarget = path.join(resourcesRoot, "backend");
const standaloneSource = path.join(webRoot, ".next", "standalone");
const staticSource = path.join(webRoot, ".next", "static");
const publicSource = path.join(webRoot, "public");
const backendSource =
  process.env.SAG_PYTHON_DIST_DIR
  || path.join(repoRoot, "apps", "api", "dist", "desktop", "sag-api");

async function exists(value) {
  try {
    await access(value);
    return true;
  } catch {
    return false;
  }
}

function isWithin(root, candidate) {
  const relative = path.relative(root, candidate);
  return relative === ""
    || (!path.isAbsolute(relative)
      && relative !== ".."
      && !relative.startsWith(`..${path.sep}`));
}

async function verifyContainedRelativeSymlinks(root) {
  const canonicalRoot = await realpath(root);
  const pending = [root];
  let symlinkCount = 0;

  while (pending.length > 0) {
    const current = pending.pop();
    const entries = await readdir(current, { withFileTypes: true });

    for (const entry of entries) {
      const entryPath = path.join(current, entry.name);
      if (entry.isSymbolicLink()) {
        const linkTarget = await readlink(entryPath);
        if (path.isAbsolute(linkTarget)) {
          throw new Error(`Packaged backend contains an absolute symlink: ${entryPath} -> ${linkTarget}`);
        }

        let resolvedTarget;
        try {
          resolvedTarget = await realpath(entryPath);
        } catch {
          throw new Error(`Packaged backend contains a broken symlink: ${entryPath} -> ${linkTarget}`);
        }
        if (!isWithin(canonicalRoot, resolvedTarget)) {
          throw new Error(`Packaged backend symlink escapes its root: ${entryPath} -> ${linkTarget}`);
        }
        symlinkCount += 1;
      } else if (entry.isDirectory()) {
        pending.push(entryPath);
      }
    }
  }

  return symlinkCount;
}

const marker = path.join(webRoot, ".next", "desktop-edition");
if ((await exists(marker) ? await readFile(marker, "utf8") : null) !== selection.fingerprint) {
  throw new Error("Web build belongs to another edition. Rebuild with npm run build:web.");
}
if (!(await exists(path.join(standaloneSource, "server.js")))) {
  throw new Error(
    "Next.js standalone output is missing. Run npm run build:web first.",
  );
}

if (!(await exists(path.join(backendSource, process.platform === "win32" ? "sag-api.exe" : "sag-api")))) {
  throw new Error(
    `Python onedir output is missing at ${backendSource}. `
    + "Run npm run build:backend first or set SAG_PYTHON_DIST_DIR.",
  );
}

await rm(resourcesRoot, { recursive: true, force: true });
await mkdir(resourcesRoot, { recursive: true });
if (selection.profile) {
  const destination = path.join(resourcesRoot, "editions", selection.profile.id);
  await mkdir(destination, { recursive: true });
  await writeFile(path.join(destination, "profile.json"), JSON.stringify(selection.profile));
  if (selection.icon) {
    await cp(selection.icon, path.join(destination, "icon.png"));
    // Preserve the source image for the UI. Only the native installer needs a square icon.
    const sharp = createRequire(path.join(webRoot, "package.json"))("sharp");
    await sharp(selection.icon)
      .resize(512, 512, { fit: "contain", background: "#ffffff00" })
      .png().toFile(path.join(resourcesRoot, "..", "desktop-icon.png"));
  }
}
// Next may trace a developer's local environment into standalone output.
const publicFile = file => !/^(?:\.env(?:\..*)?|\.secret|\.data|sag\.db|connection\.json)$/i.test(path.basename(file));
const standaloneModules = path.join(standaloneSource, "node_modules");
const packagedModules = path.join(webTarget, "runtime_modules");
if (!(await exists(standaloneModules))) {
  throw new Error("Next.js standalone output does not contain node_modules.");
}
// electron-builder excludes node_modules. Copy straight to the NODE_PATH
// directory so Windows readers can't block a rename of the populated tree.
await cp(standaloneSource, webTarget, {
  recursive: true,
  filter: file => file !== standaloneModules && publicFile(file),
});
await cp(standaloneModules, packagedModules, { recursive: true, filter: publicFile });
await mkdir(path.join(webTarget, ".next"), { recursive: true });
await cp(staticSource, path.join(webTarget, ".next", "static"), { recursive: true });
if (await exists(publicSource)) {
  const unusedBrandAssets = new Set(["aim-kb.png", "beihang-emblem.png", "sag-icon.png"]);
  if (selection.icon) unusedBrandAssets.add("shanghuo-emblem.png");
  await cp(publicSource, path.join(webTarget, "public"), {
    recursive: true,
    filter: file => publicFile(file) && !unusedBrandAssets.has(path.basename(file)),
  });
}
await mkdir(backendTarget, { recursive: true });
const packagedBackend = path.join(backendTarget, "sag-api");
// PyInstaller emits relative symlinks for shared libraries and, on the GitHub
// macOS runner, Python.framework. Resolving those links while copying makes
// them point outside the app bundle and causes codesign to reject the bundle.
await cp(backendSource, packagedBackend, {
  recursive: true,
  verbatimSymlinks: true,
  // uv's editable install records the local checkout URL, including the user name.
  filter: file => !(path.basename(file) === "direct_url.json"
    && /^sag_api-.*\.dist-info$/i.test(path.basename(path.dirname(file)))),
});
const backendSymlinkCount = await verifyContainedRelativeSymlinks(packagedBackend);

const desktopPackage = JSON.parse(
  await readFile(path.join(desktopRoot, "package.json"), "utf8"),
);
const webPackage = JSON.parse(
  await readFile(path.join(webRoot, "package.json"), "utf8"),
);
const backendInit = await readFile(
  path.join(repoRoot, "apps", "api", "sag_api", "__init__.py"),
  "utf8",
);
const backendVersion = /^__version__ = "(\d+\.\d+\.\d+)"$/m.exec(backendInit)?.[1];
if (!backendVersion) {
  throw new Error("Backend runtime version is missing from apps/api/sag_api/__init__.py.");
}
await writeFile(
  path.join(resourcesRoot, "runtime-manifest.json"),
  `${JSON.stringify(
    {
      desktopVersion: desktopPackage.version,
      webVersion: webPackage.version,
      backendVersion,
      ...(selection.profile && {
        edition: { id: selection.profile.id, fingerprint: selection.fingerprint }, productName: selection.productName,
      }),
      apiPort: Number(process.env.SAG_DESKTOP_API_PORT || 8000),
      generatedAt: new Date().toISOString(),
    },
    null,
    2,
  )}\n`,
  "utf8",
);

console.log(
  `Prepared desktop resources in ${resourcesRoot} `
  + `(verified ${backendSymlinkCount} backend symlinks)`,
);
