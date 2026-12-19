// Native releases are built on the target OS. Keep the existing Mac signing identity.
const windows = process.platform === "win32";
const windowsProduct = "AIM Knowledge Base";
const updateBaseUrl = process.env.SAG_UPDATE_BASE_URL?.replace(/\/+$/, "");
const updateGitHubRepository = process.env.SAG_UPDATE_GITHUB_REPOSITORY?.trim();
const shouldNotarize = process.env.SAG_NOTARIZE === "true";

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
  appId: process.env.SAG_DESKTOP_APP_ID || (windows ? "io.github.boyanilu.aimkb" : "ai.zleap.sag"),
  productName: windows ? windowsProduct : "SAG",
  ...(windows && {
    extraMetadata: {
      name: "aim-knowledge-base-desktop",
      productName: windowsProduct,
      description: "AIM Knowledge Base for Windows",
      author: { name: "AIM Knowledge Base contributors" },
    },
  }),
  copyright: windows ? "Copyright © AIM Knowledge Base contributors" : "Copyright © Zleap AI",
  asar: true,
  compression: "normal",
  npmRebuild: false,
  electronUpdaterCompatibility: ">=2.16",
  directories: {
    output: "release",
    buildResources: "assets"
  },
  files: [
    "dist/**/*",
    windows ? "assets/aim-splash.html" : "assets/splash.html",
    "assets/workspaces.html",
    "assets/workspaces.js",
    windows ? "assets/aim.png" : "assets/icon-master.png",
    "package.json"
  ],
  extraResources: [
    {
      from: "build/resources/web",
      to: "web"
    },
    {
      from: "build/resources/backend",
      to: "backend"
    },
    {
      from: "build/resources/runtime-manifest.json",
      to: "runtime-manifest.json"
    }
  ],
  mac: {
    icon: "assets/icon.icns",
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
    artifactName: "SAG-${version}-mac-${arch}.${ext}",
    hardenedRuntime: true,
    gatekeeperAssess: false,
    notarize: shouldNotarize
  },
  dmg: {
    sign: false
  },
  win: {
    icon: "assets/aim.ico",
    target: [
      {
        target: "nsis",
        arch: ["x64"]
      }
    ],
    artifactName: "AIM-Knowledge-Base-Setup-${version}-win-${arch}.${ext}"
  },
  nsis: {
    oneClick: false,
    perMachine: false,
    allowElevation: false,
    allowToChangeInstallationDirectory: true,
    include: "assets/installer.nsh",
    createDesktopShortcut: true,
    createStartMenuShortcut: true,
    shortcutName: windowsProduct,
    installerIcon: "assets/aim.ico",
    uninstallerIcon: "assets/aim.ico",
    installerHeaderIcon: "assets/aim.ico",
    differentialPackage: true,
    deleteAppDataOnUninstall: false
  },
  // Explicit null prevents electron-builder from inferring a GitHub update channel for local builds.
  ...(windows || publish ? { publish } : {})
};
