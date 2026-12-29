import { access } from "node:fs/promises";
import { spawn } from "node:child_process";
import path from "node:path";
import { fileURLToPath } from "node:url";

const desktopRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const apiRoot = path.resolve(desktopRoot, "../api");
const pyinstallerConfig = path.join(apiRoot, "build", "pyinstaller", ".config");
const python =
  process.env.SAG_DESKTOP_PYTHON
  || path.join(
    apiRoot,
    ".venv",
    process.platform === "win32" ? "Scripts/python.exe" : "bin/python",
  );

try {
  await access(python);
} catch {
  throw new Error(
    `Python virtual environment not found at ${python}. `
    + "Set SAG_DESKTOP_PYTHON or create apps/api/.venv first.",
  );
}

// Freeze the same backend for all editions. Its imports must not open any library.
const buildEnv = Object.fromEntries(Object.entries(process.env)
  .filter(([key]) => !/^(SAG_|AIM_|DSH_|KG_|PYTHONPATH$)/i.test(key)));
buildEnv.PYTHON_DOTENV_DISABLED = "1";
// Exercise the same image-vector imports as a new desktop profile before freezing.
const probe = spawn(python, ["-c", "import PyInstaller, dashscope, sag_api.sag.image_vectors"], {
  cwd: apiRoot,
  env: buildEnv,
  stdio: "inherit",
});
const probeCode = await new Promise((resolve) => {
  probe.once("exit", (code) => resolve(code ?? 1));
});
if (probeCode !== 0) {
  throw new Error(
    "Could not import the desktop runtime. Run uv sync --frozen --extra desktop in apps/api.",
  );
}

// The spec verifies the installed engine's version and source against uv.lock.
const child = spawn(
  python,
  [
    "-m",
    "PyInstaller",
    "--clean",
    "--noconfirm",
    "--distpath",
    path.join(apiRoot, "dist", "desktop"),
    "--workpath",
    path.join(apiRoot, "build", "pyinstaller"),
    path.join(apiRoot, "packaging", "sag-api.spec"),
  ],
  {
    cwd: apiRoot,
    env: {
      ...buildEnv,
      PYINSTALLER_CONFIG_DIR: pyinstallerConfig,
    },
    stdio: "inherit",
  },
);

const exitCode = await new Promise((resolve) => {
  child.once("exit", (code) => resolve(code ?? 1));
});

if (exitCode !== 0) process.exit(exitCode);
