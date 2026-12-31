import { constants, lstatSync, readFileSync } from "node:fs";
import { lstat, open } from "node:fs/promises";
import path from "node:path";
import { defaultAppConfigDirectory } from "../../../shared/cli/config-path.js";
import { CliError, exitCodes } from "../../../shared/cli/errors.js";

const fallback = "http://127.0.0.1:8000";
const maxBytes = 16 * 1024;

// Read only the launcher's public profile for help and command registration.
// Discovery must independently verify this selection before looking up a login.
export function selectedEdition(env: NodeJS.ProcessEnv): { id: string; web: string; features: string[] } | undefined {
  const id = env.AIM_EDITION_ID;
  const file = env.SAG_EDITION_FILE;
  if (id === undefined && file === undefined) return;
  try {
    if (!id || !/^[a-z][a-z0-9-]{0,31}$/u.test(id) || !file || !path.isAbsolute(file) ||
        /^[\\/]{2}/u.test(file) || path.basename(file) !== "profile.json" || path.basename(path.dirname(file)) !== id)
      throw new Error();
    const info = lstatSync(file);
    if (!info.isFile() || info.size > maxBytes) throw new Error();
    const profile = JSON.parse(readFileSync(file, "utf8"));
    if (profile?.id !== id || typeof profile.web !== "string" || !profile.web.trim() ||
        !Array.isArray(profile.features) || !profile.features.every((item: unknown) => typeof item === "string") ||
        new Set(profile.features).size !== profile.features.length) throw new Error();
    return { id, web: profile.web, features: profile.features };
  } catch {
    throw new CliError("CONFIG_CONFLICT", "Invalid edition profile. Restart with the edition launcher.", {
      exitCode: exitCodes.configConflict,
    });
  }
}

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

async function readDescriptor(file: string, optional: boolean): Promise<{ origin: string; instanceId?: unknown }> {
  if (!path.isAbsolute(file) || !/\.json$/iu.test(file) || /^[\\/]{2}/u.test(file)
    || (process.platform === "win32" && !/^[a-z]:[\\/][^:]+$/iu.test(file))) throw new Error();
  const info = await lstat(file).catch((error: NodeJS.ErrnoException) => {
    if (optional && error.code === "ENOENT") return undefined;
    throw error;
  });
  if (!info) return { origin: fallback };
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
    return { origin: localOrigin(exported?.apiUrl, true), instanceId: exported?.instanceId };
  } finally {
    await handle.close();
  }
}

/** Address discovery only. Never use a connector credential to authorize a personal session. */
export async function discoverLocalOrigin(environment: NodeJS.ProcessEnv, edition = selectedEdition(environment)): Promise<string> {
  try {
    const port = environment.SAG_DESKTOP_PORT ?? environment.SAG_DESKTOP_API_PORT;
    if (edition !== undefined) {
      const file = environment.SAG_DSH_CONNECTION_FILE;
      const origin = localOrigin(environment.SAG_DSH_PUBLIC_URL);
      // A previous edition can leave a valid export for a port that has since
      // been reused. Pin the operation journal and export to this library.
      if (!file || path.basename(file) !== "connection.json" || path.basename(path.dirname(file)) !== edition.id ||
          environment.SAG_CLI_CONFIG !== path.join(path.dirname(file), "aimkb", "config.yaml") ||
          !port || !/^[1-9]\d{0,4}$/u.test(port) || port !== environment.SAG_DESKTOP_API_PORT ||
          origin !== localOrigin("http://127.0.0.1:" + port) || origin !== localOrigin(environment.SAG_CLIENT_PUBLIC_URL))
        throw new Error();
      const descriptor = await readDescriptor(file, false);
      if (descriptor.origin !== origin || typeof descriptor.instanceId !== "string" ||
          !/^[a-f0-9]{32}$/u.test(descriptor.instanceId)) throw new Error();
      const response = await fetch(origin + "/api/v1/system/health", {
        redirect: "error", signal: AbortSignal.timeout(5000),
      });
      const health = await response.json();
      if (!response.ok || health?.status !== "ok" || health.edition !== edition.id ||
          health.instanceId !== descriptor.instanceId ||
          !Array.isArray(health.features) || health.features.length !== edition.features.length ||
          !edition.features.every(feature => health.features.includes(feature))) throw new Error();
      return origin;
    }
    if (port !== undefined) {
      if (!/^[1-9]\d{0,4}$/u.test(port)) throw new Error();
      return localOrigin("http://127.0.0.1:" + port);
    }
    if (environment.SAG_DSH_PUBLIC_URL !== undefined) return localOrigin(environment.SAG_DSH_PUBLIC_URL);
    const explicit = environment.SAG_DSH_CONNECTION_FILE;
    const file = explicit ?? defaultDescriptor(environment);
    return file === undefined ? fallback : (await readDescriptor(file, explicit === undefined)).origin;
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
