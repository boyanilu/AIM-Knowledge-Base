import { existsSync } from "node:fs";
import path from "node:path";

export type StorageBootstrapPolicy = "prompt" | "windows_fresh";

/** Format the local HTTP origin used by the desktop API and its consumers. */
export function localHttpOrigin(host: string, port: number): string {
  const authority = host.includes(":") && !host.startsWith("[")
    ? `[${host}]`
    : host;
  return `http://${authority}:${port}`;
}

/** Build backend environment values from the desktop runtime's selected API address. */
export function desktopApiEnvironment(
  host: string,
  port: number,
): Record<
  "SAG_DESKTOP_HOST" | "SAG_DESKTOP_PORT" | "SAG_DSH_PUBLIC_URL",
  string
> {
  return {
    SAG_DESKTOP_HOST: host,
    SAG_DESKTOP_PORT: String(port),
    SAG_DSH_PUBLIC_URL: localHttpOrigin(host, port),
  };
}

export type WindowsStorage = {
  cwd: string;
  data: string;
  logs: string | null;
  relative: "./.data" | "../data";
};

function hasLibrary(directory: string): boolean {
  return ["sag.db", "engine", "uploads", ".storage-upgrades"]
    .some(name => existsSync(path.join(directory, name)));
}

/** NSIS owns only <chosen folder>/app. Keep old profiles in place and never
 * write a new library inside an unpacked build that packaging can replace. */
export function windowsStorage(userData: string, resources?: string): WindowsStorage {
  const program = resources && path.dirname(resources);
  const root = program && path.basename(program).toLowerCase() === "app" ? path.dirname(program) : null;
  const legacy = path.join(userData, ".data");
  if (!root || (hasLibrary(legacy) && !hasLibrary(path.join(root, "data")))) {
    return { cwd: userData, data: legacy, logs: null, relative: "./.data" };
  }
  return {
    cwd: path.join(root, "config"),
    data: path.join(root, "data"),
    logs: path.join(root, "logs"),
    relative: "../data",
  };
}

/** The Python working directory owns .env. Keep database URLs relative so
 * Windows drive letters, spaces and percent signs never need URL escaping. */
export function windowsProfileEnvironment(
  userData: string,
  storage = windowsStorage(userData),
  roaming?: string,
): Record<string, string> {
  return {
    SAG_DESKTOP_PROFILE: "aim",
    SAG_DESKTOP_MINERU_PERMISSION: path.join(userData, "mineru-loopback-port"),
    SAG_DSH_CONNECTION_FILE: roaming
      ? path.join(roaming, "AIM-KB", "connection.json")
      : path.join(userData, "dsh-connection.json"),
    SAG_DATABASE_URL: `sqlite+aiosqlite:///${storage.relative}/sag.db`,
    SAG_DATA_DIR: `${storage.relative}/engine`,
    SAG_UPLOAD_DIR: path.resolve(storage.data, "uploads"),
  };
}

// The legacy value selects Windows backup preservation only; rebuilds require confirmation.
export function storageBootstrapPolicy(
  platform: NodeJS.Platform,
): StorageBootstrapPolicy {
  return platform === "win32" ? "windows_fresh" : "prompt";
}
