import os from "node:os";
import path from "node:path";

export interface ConfigPathOptions {
  platform?: NodeJS.Platform;
  homeDirectory?: string;
  environment?: NodeJS.ProcessEnv;
}

export function defaultAppConfigDirectory(
  application: string,
  options: ConfigPathOptions = {},
): string {
  const platform = options.platform ?? process.platform;
  const homeDirectory = options.homeDirectory ?? os.homedir();
  const environment = options.environment ?? process.env;

  if (platform === "darwin") {
    return path.join(homeDirectory, "Library", "Application Support", application);
  }
  if (platform === "win32") {
    return path.join(
      environment.APPDATA || path.join(homeDirectory, "AppData", "Roaming"),
      application,
    );
  }
  return path.join(
    environment.XDG_CONFIG_HOME || path.join(homeDirectory, ".config"),
    application,
  );
}
