import { CliError, exitCodes } from "../../../shared/cli/errors.js";
import path from "node:path";

import {
  defaultAppConfigDirectory,
  type ConfigPathOptions,
} from "../../../shared/cli/config-path.js";

export type { ConfigPathOptions } from "../../../shared/cli/config-path.js";

export function defaultConfigPath(options: ConfigPathOptions = {}): string {
  const override = (options.environment ?? process.env).SAG_CLI_CONFIG;
  if (override) {
    if (
      !(
        (options.platform ?? process.platform) === "win32" ? path.win32 : path
      ).isAbsolute(override)
    )
      throw new CliError(
        "INVALID_ARGUMENT",
        "SAG_CLI_CONFIG must be an absolute path",
        { exitCode: exitCodes.invalidArgument },
      );
    return override;
  }
  return path.join(defaultAppConfigDirectory("sag-cli", options), "config.yaml");
}
