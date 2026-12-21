import { randomUUID } from "node:crypto";
import { mkdir, readFile, rename, unlink, writeFile } from "node:fs/promises";
import path from "node:path";
import { isDeepStrictEqual } from "node:util";

import { parse, stringify } from "yaml";

import { CliError, exitCodes } from "../../../shared/cli/errors.js";
import { withFileLock } from "../authentication/session-store.js";
import { parseApiBasePath, parseConnectionUrl, profileOrThrow, validateProfileName } from "./resolve.js";
import {
  cliConfigSchema,
  emptyConfig,
  getOwnProfile,
  MAX_TIMEOUT_MS,
  profileSchema,
  type CliConfig,
  type Profile,
} from "./schema.js";

export interface ProfileSummary extends Profile {
  name: string;
  current: boolean;
}

export class ConfigStore {
  constructor(readonly filePath: string) {}

  async load(): Promise<CliConfig> {
    let raw: string;
    try {
      raw = await readFile(this.filePath, "utf8");
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code === "ENOENT") {
        return emptyConfig();
      }
      throw error;
    }

    try {
      const loaded = parse(raw) as CliConfig;
      if (loaded.version !== 1 && loaded.version !== 2)
        throw new Error("Unsupported profile schema version");
      return cliConfigSchema.parse({
        ...loaded,
        version: 2,
        profiles: Object.fromEntries(
          Object.entries(loaded.profiles).map(([name, profile]) => [
            name,
            normalizeProfile(profile),
          ]),
        ),
      });
    } catch (cause) {
      throw new CliError("CONFIG_CONFLICT", "CLI config is invalid", {
        exitCode: exitCodes.configConflict,
        cause,
        hint: `Review or restore ${this.filePath}.`,
      });
    }
  }

  // An atomic rename protects readers. Lock the entire edit so two CLI
  // processes cannot overwrite each other's changes to the same YAML file.
  async #update<T>(edit: (config: CliConfig) => T): Promise<T> {
    const unavailable = () => new CliError("CONFIG_CONFLICT", "Cannot lock the CLI config", {
      exitCode: exitCodes.configConflict,
    });
    await mkdir(path.dirname(this.filePath), { recursive: true, mode: 0o700 })
      .catch(() => { throw unavailable(); });
    return withFileLock(this.filePath, async () => {
      const config = await this.load();
      const result = edit(config);
      await this.#save(config);
      return result;
    }, unavailable);
  }

  async #save(config: CliConfig): Promise<void> {
    const validated = cliConfigSchema.parse({ ...config, version: 2 });
    const directory = path.dirname(this.filePath);
    const temporaryPath = path.join(
      directory,
      `.${path.basename(this.filePath)}.${randomUUID()}.tmp`,
    );
    try {
      await writeFile(temporaryPath, stringify(validated), {
        encoding: "utf8",
        mode: 0o600,
      });
      await rename(temporaryPath, this.filePath);
    } catch (error) {
      await unlink(temporaryPath).catch(() => undefined);
      throw error;
    }
  }

  async addProfile(
    name: string,
    url: string,
    options: Partial<Omit<Profile, "url" | "credentialRef">> = {},
  ): Promise<ProfileSummary> {
    validateProfileName(name);
    const endpoint = parseConnectionUrl(url);
    const apiBasePath =
      options.apiBasePath ??
      endpoint.apiBasePath ??
      (options.authMode === "device" || options.deployment === "fnos" ? "/client/v1/api" : "/api/v1");
    return this.#update((config) => {
      const existing = getOwnProfile(config, name);
      if (existing && existing.url !== endpoint.url) {
        throw new CliError(
          "CONFIG_CONFLICT",
          `Profile already points to a different SAG origin: ${name}`,
          {
            exitCode: exitCodes.configConflict,
            hint: "Remove the profile first or choose another name.",
          },
        );
      }
      const profile = normalizeProfile({
        ...existing,
        ...options,
        url: endpoint.url,
        // Separate re-created profiles and same-name profiles in other configs.
        credentialRef: existing?.credentialRef ?? `sag-cli/${name}/${randomUUID()}`,
        apiBasePath,
      });
      if (existing && !isDeepStrictEqual(profile, existing))
        throw new CliError(
          "CONFIG_CONFLICT",
          "Profile already has different connection settings; use a new profile name",
          { exitCode: exitCodes.configConflict },
        );
      config.profiles[name] = profile;
      config.currentProfile ??= name;
      return { name, current: config.currentProfile === name, ...profile };
    });
  }

  async listProfiles(): Promise<ProfileSummary[]> {
    const config = await this.load();
    return Object.entries(config.profiles)
      .sort(([left], [right]) => left.localeCompare(right))
      .map(([name, profile]) => ({
        name,
        current: config.currentProfile === name,
        ...profile,
      }));
  }

  async getProfile(name?: string): Promise<ProfileSummary> {
    const config = await this.load();
    const selectedName = name ?? config.currentProfile;
    const profile = selectedName && getOwnProfile(config, selectedName);
    if (!selectedName || !profile) {
      throw new CliError("RESOURCE_NOT_FOUND", "Profile not found", {
        exitCode: exitCodes.resourceNotFound,
        hint: "Run `aimkb profile add <name> <url>` first.",
      });
    }
    return {
      name: selectedName,
      current: config.currentProfile === selectedName,
      ...profile,
    };
  }

  async useProfile(name: string): Promise<ProfileSummary> {
    return this.#update((config) => {
      const profile = profileOrThrow(config, name);
      config.currentProfile = name;
      return { name, current: true, ...profile };
    });
  }

  async removeProfile(name: string): Promise<void> {
    return this.#update((config) => {
      profileOrThrow(config, name);
      delete config.profiles[name];
      if (config.currentProfile === name) {
        config.currentProfile = Object.keys(config.profiles).sort()[0];
        if (!config.currentProfile) delete config.currentProfile;
      }
    });
  }
}

function invalid(message: string) {
  return new CliError("INVALID_ARGUMENT", message, { exitCode: exitCodes.invalidArgument });
}

export function normalizeProfile(profile: Profile): Profile {
  const endpoint = parseConnectionUrl(profile.url);
  const apiBasePath = parseApiBasePath(
    profile.apiBasePath ?? endpoint.apiBasePath ?? "/api/v1",
  );
  const authMode =
    profile.authMode ?? (apiBasePath.endsWith("/client/v1/api") ? "device" : "legacy");
  if ((authMode === "device") !== apiBasePath.endsWith("/client/v1/api"))
    throw invalid("Profile authentication mode and API prefix disagree");
  const url = endpoint.url;
  if (profile.credentialStore === "file" && authMode !== "device")
    throw invalid("File session stores require device authentication");
  if (
    profile.credentialStore === "file" &&
    (!profile.sessionFile || !path.isAbsolute(profile.sessionFile))
  )
    throw invalid("File sessions require an explicit absolute --session-file");
  if (!profileSchema.shape.timeouts.safeParse(profile.timeouts).success)
    throw invalid(`Profile timeouts must be integer milliseconds from 1 to ${MAX_TIMEOUT_MS}`);
  if (profile.webUrl) {
    if (!URL.canParse(profile.webUrl)) throw invalid("Invalid profile Web URL");
    const web = new URL(profile.webUrl);
    if (
      !["http:", "https:"].includes(web.protocol) ||
      web.username ||
      web.password ||
      web.hash
    )
      throw invalid("Unsafe profile Web URL");
  }
  return {
    ...profile,
    url,
    apiBasePath,
    deployment: profile.deployment ?? "standard",
    authMode,
    credentialStore: profile.credentialStore ?? "keychain",
    timeouts: profile.timeouts ?? {
      connectionMs: 15000,
      retrievalMs: 60000,
      uploadMs: 120000,
      jobWaitMs: 300000,
    },
  };
}
