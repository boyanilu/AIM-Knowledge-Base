import { constants } from "node:fs";
import { lstat, open } from "node:fs/promises";
import path from "node:path";
import { defaultAppConfigDirectory } from "../../../shared/cli/config-path.js";
import { CliError, exitCodes } from "../../../shared/cli/errors.js";

const fallback = "http://127.0.0.1:8000";
const maxBytes = 16 * 1024;

function localOrigin(value: unknown, descriptor = false): string {
  // Check the raw authority and path before URL can normalize "..", backslashes,
  // alternate IP spellings or an empty query into an apparently valid origin.
  const match = typeof value === "string" &&
    /^(https?:\/\/(?:localhost|\[::1\]|127(?:\.(?:0|[1-9]\d{0,2})){3})(?::[1-9]\d{0,4})?)(.*)$/iu.exec(value);
  if (!match || !(descriptor ? ["/api/v1", "/api/v1/"] : ["", "/"]).includes(match[2]))
    throw new Error();
  return new URL(match[1]).origin; // Also checks IPv4 octets and the port range.
}

function defaultDescriptor(environment: NodeJS.ProcessEnv): string | undefined {
  const windows = process.platform === "win32";
  const mac = process.platform === "darwin";
  const home = windows ? environment.USERPROFILE : environment.HOME;
  const base = windows ? environment.APPDATA : mac ? undefined : environment.XDG_CONFIG_HOME;
  if (!base && !home) return undefined;
  const options = { environment, homeDirectory: home ?? "" };
  if (windows) return path.join(defaultAppConfigDirectory("AIM-KB", options), "connection.json");
  return path.join(defaultAppConfigDirectory(mac ? "SAG" : "sag", options), "dsh-connection.json");
}

async function descriptorOrigin(file: string, optional: boolean): Promise<string> {
  if (!path.isAbsolute(file) || !/\.json$/iu.test(file) || /^[\\/]{2}/u.test(file)
    || (process.platform === "win32" && !/^[a-z]:[\\/][^:]+$/iu.test(file))) throw new Error();
  const info = await lstat(file).catch((error: NodeJS.ErrnoException) => {
    if (optional && error.code === "ENOENT") return undefined;
    throw error;
  });
  if (!info) return fallback;
  if (!info.isFile() || !info.size || info.size > maxBytes) throw new Error();
  const handle = await open(file, constants.O_RDONLY | (constants.O_NOFOLLOW ?? 0) | (constants.O_NONBLOCK ?? 0));
  try {
    const current = await handle.stat();
    if (!current.isFile() || current.dev !== info.dev || current.ino !== info.ino || current.size !== info.size)
      throw new Error();
    const buffer = Buffer.alloc(info.size + 1);
    const { bytesRead } = await handle.read(buffer);
    if (bytesRead !== info.size) throw new Error();
    const exported = JSON.parse(new TextDecoder("utf-8", { fatal: true }).decode(buffer.subarray(0, bytesRead)));
    return localOrigin(exported?.apiUrl, true);
  } finally {
    await handle.close();
  }
}

/** Address discovery only. Never use a connector credential to authorize a personal session. */
export async function discoverLocalOrigin(environment: NodeJS.ProcessEnv): Promise<string> {
  try {
    const port = environment.SAG_DESKTOP_PORT ?? environment.SAG_DESKTOP_API_PORT;
    const edition = environment.AIM_EDITION_ID;
    if (edition !== undefined) {
      const file = environment.SAG_DSH_CONNECTION_FILE;
      const origin = localOrigin(environment.SAG_DSH_PUBLIC_URL);
      if (!edition || !file || origin !== "http://127.0.0.1:" + port ||
          port !== environment.SAG_DESKTOP_API_PORT || await descriptorOrigin(file, false) !== origin)
        throw new Error();
      const response = await fetch(origin + "/api/v1/system/health", {
        redirect: "error", signal: AbortSignal.timeout(5000),
      });
      const health = await response.json();
      if (!response.ok || health?.status !== "ok" || health.edition !== edition) throw new Error();
      return origin;
    }
    if (port !== undefined) {
      if (!/^[1-9]\d{0,4}$/u.test(port)) throw new Error();
      return localOrigin("http://127.0.0.1:" + port);
    }
    if (environment.SAG_DSH_PUBLIC_URL !== undefined) return localOrigin(environment.SAG_DSH_PUBLIC_URL);
    const explicit = environment.SAG_DSH_CONNECTION_FILE;
    const file = explicit ?? defaultDescriptor(environment);
    return file === undefined ? fallback : await descriptorOrigin(file, explicit === undefined);
  } catch {
    // URL, JSON and filesystem errors can contain credentials or private paths.
    throw new CliError("CONFIG_CONFLICT", "Cannot determine a trusted local SAG address", {
      exitCode: exitCodes.configConflict,
      hint: environment.AIM_EDITION_ID !== undefined
        ? "Restart this edition and check its connection export and API port."
        : "Check the desktop port and SAG connection export or select a saved profile.",
    });
  }
}
