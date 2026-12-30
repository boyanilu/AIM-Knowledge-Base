// Native releases are built on the target OS. Preserve the published Windows upgrade identity.
const { author } = require("./package.json");
const { profile, fingerprint, icon: editionIcon, portalName, productName, release, resources } = require("./scripts/edition.cjs");
const windows = process.platform === "win32";
const defaultId = windows ? "io.github.boyanilu.aimkb" : "ai.aimlab.sag";
const suffix = profile ? "-" + profile.id : "";
// electron-builder converts this PNG for the app and the NSIS installer/uninstaller.
const icon = "assets/aim.png";
const updateBaseUrl = process.env.SAG_UPDATE_BASE_URL?.replace(/\/+$/, "");
const updateGitHubRepository = process.env.SAG_UPDATE_GITHUB_REPOSITORY?.trim();
const shouldNotarize = process.env.SAG_NOTARIZE === "true";

if (profile && (updateBaseUrl || updateGitHubRepository || process.env.SAG_DESKTOP_APP_ID)) {
  throw new Error("An edition has a fixed application ID and cannot use a shared update channel.");
}
if (updateBaseUrl && updateGitHubRepository) {
  throw new Error(
    "Configure only one update provider: SAG_UPDATE_BASE_URL or SAG_UPDATE_GITHUB_REPOSITORY.",
  );
}

function githubPublishConfig(repository) {
  if (!repository) return null;
  const parts = repository.split("/");
  if (!/^[A-Za-z0-9_-]+\/[A-Za-z0-9_.-]+$/.test(repository) || parts[1] === "..") {
    throw new Error("SAG_UPDATE_GITHUB_REPOSITORY must use the owner/repository format.");
  }
  return {
    provider: "generic",
    url: `https://github.com/${repository}/releases/download/desktop-manual-updates`,
    useMultipleRangeRequest: false,
  };
}

const publish = githubPublishConfig(updateGitHubRepository)
  || (updateBaseUrl ? { provider: "generic", url: updateBaseUrl } : null);

/** @type {import('electron-builder').Configuration} */
module.exports = {
  appId: profile ? defaultId + "." + profile.id : (process.env.SAG_DESKTOP_APP_ID || defaultId),
  // The installer shows the portal name. Keep the original executable, NSIS
  // directory and Electron userData name so existing installs upgrade in place.
  productName: windows && !profile ? portalName : productName,
  extraMetadata: {
    description: portalName,
    ...((windows || profile) && {
      name: "aim-knowledge-base-desktop" + suffix,
      productName,
      ...(profile && { aimEdition: { id: profile.id, fingerprint } }),
      author: { name: author },
    }),
  },
  copyright: `Copyright © ${author}`,
  asar: true,
  compression: "normal",
  npmRebuild: false,
  electronUpdaterCompatibility: ">=2.16",
  directories: {
    output: release,
    buildResources: "assets"
  },
  files: [
    "dist/**/*",
    "assets/splash.html",
    "assets/brand.js",
    "assets/workspaces.html",
    "assets/workspaces.js",
    icon,
    ...(profile && !editionIcon ? ["assets/wordmark.png", "assets/wordmark-background.svg"] : []),
    "package.json"
  ],
  extraResources: [
    {
      from: resources + "/web",
      to: "web"
    },
    {
      from: resources + "/backend",
      to: "backend"
    },
    {
      from: resources + "/runtime-manifest.json",
      to: "runtime-manifest.json"
    },
    ...(profile ? [{ from: resources + "/editions/" + profile.id, to: "editions/" + profile.id }] : []),
  ],
  mac: {
    icon,
    category: "public.app-category.productivity",
    target: [
      {
        target: "dmg",
        arch: ["arm64"]
      },
      {
        target: "zip",
        arch: ["arm64"]
      }
    ],
    artifactName: "SAG" + suffix + "-${version}-mac-${arch}.${ext}",
    hardenedRuntime: true,
    gatekeeperAssess: false,
    notarize: shouldNotarize
  },
  dmg: {
    sign: false
  },
  win: {
    executableName: productName,
    icon,
    target: [
      {
        target: "nsis",
        arch: ["x64"]
      }
    ],
    artifactName: "AIM-Knowledge-Base" + suffix + "-Setup-${version}-win-${arch}.${ext}"
  },
  nsis: {
    oneClick: false,
    perMachine: false,
    allowElevation: false,
    allowToChangeInstallationDirectory: true,
    include: "assets/installer.nsh",
    createDesktopShortcut: true,
    createStartMenuShortcut: true,
    shortcutName: profile ? portalName + " (" + profile.id + ")" : portalName,
    differentialPackage: true,
    deleteAppDataOnUninstall: false
  },
  // Explicit null prevents electron-builder from inferring a GitHub update channel for local builds.
  ...(windows || publish || profile ? { publish } : {})
};
