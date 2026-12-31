import { normalizeApiBasePath } from "@zleap-ai/sag-sdk/personal";
import { CliError, exitCodes } from "../../../shared/cli/errors.js";
import { getOwnProfile, type CliConfig, type Profile } from "./schema.js";
import { selectedEdition } from "./discovery.js";

const PROFILE_NAME = /^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$/u;
const CREDENTIAL_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/u;
const STRIPPED_PATHS = new Set(["/", "/api/v1", "/api/v1/"]);

export type ConnectionSource =
  | "explicit-url"
  | "explicit-profile"
  | "environment-url"
  | "environment-profile"
  | "current-profile"
  | "local-probe";

export interface ConnectionOptions {
  url?: string;
  profile?: string;
}

export interface ResolvedConnection {
  url: string;
  edition?: ReturnType<typeof selectedEdition>;
  /** Only set after unauthenticated SAG discovery for this invocation. */
  detectedMode?: "local" | "password";
  profileName?: string;
  credentialRef?: string;
  profile?: Profile;
  apiBasePath?: string;
  environmentToken?: string;
  source: ConnectionSource;
}

/** Don't print a private data directory or suggest a command that loses it. */
export function editionLauncher(connection: ResolvedConnection): string | undefined {
  if (!connection.edition) return;
  return "the original launcher (edition " + connection.edition.id + ", --api-port " +
    (new URL(connection.url).port || "80") + ", same --web-port and --data-home settings) followed by --";
}

export function validateProfileName(name: string): string {
  if (!PROFILE_NAME.test(name)) {
    throw new CliError("INVALID_ARGUMENT", `Invalid profile name: ${name}`, {
      exitCode: exitCodes.invalidArgument,
      hint: "Use 1-64 letters, numbers, hyphens, or underscores.",
    });
  }
  return name;
}

/** Accept the original per-name key and the per-profile keys created since then. */
export function isProfileCredentialRef(name: string, ref: string | undefined): boolean {
  if (typeof name !== "string" || !PROFILE_NAME.test(name) || typeof ref !== "string") return false;
  const prefix = `sag-cli/${name}`;
  return ref === prefix ||
    (ref.startsWith(prefix + "/") && CREDENTIAL_ID.test(ref.slice(prefix.length + 1)));
}

export function normalizeOrigin(input: string): string {
  let url: URL;
  try {
    url = new URL(input);
  } catch (cause) {
    throw new CliError("INVALID_ARGUMENT", `Invalid SAG URL: ${input}`, {
      exitCode: exitCodes.invalidArgument,
      cause,
      hint: "Use an absolute HTTP or HTTPS URL such as http://localhost:8000.",
    });
  }

  if (!["http:", "https:"].includes(url.protocol)) {
    throw new CliError("INVALID_ARGUMENT", "SAG URL must use HTTP or HTTPS", {
      exitCode: exitCodes.invalidArgument,
    });
  }
  if (url.username || url.password) {
    throw new CliError("INVALID_ARGUMENT", "SAG URL must not contain credentials", {
      exitCode: exitCodes.invalidArgument,
    });
  }
  if (url.search || url.hash) {
    throw new CliError(
      "INVALID_ARGUMENT",
      "SAG URL must not contain a query string or fragment",
      { exitCode: exitCodes.invalidArgument },
    );
  }
  if (!STRIPPED_PATHS.has(url.pathname)) {
    throw new CliError(
      "INVALID_ARGUMENT",
      `Unsupported path in SAG URL: ${url.pathname}`,
      {
        exitCode: exitCodes.invalidArgument,
        hint: "Store the SAG origin without an API path.",
      },
    );
  }
  return url.origin;
}

export function profileOrThrow(config: CliConfig, name: string): Profile {
  validateProfileName(name);
  const profile = getOwnProfile(config, name);
  if (!profile) {
    throw new CliError("RESOURCE_NOT_FOUND", `Profile not found: ${name}`, {
      exitCode: exitCodes.resourceNotFound,
      hint: "Run `aimkb profile list` to view configured profiles.",
    });
  }
  if (profile.credentialStore !== "file" && !isProfileCredentialRef(name, profile.credentialRef))
    throw new CliError("CONFIG_CONFLICT", "Saved credential does not belong to the selected profile", {
      exitCode: exitCodes.configConflict,
    });
  return profile;
}

function withOptionalFields(
  base: Pick<ResolvedConnection, "url" | "source" | "apiBasePath">,
  profileName: string | undefined,
  profile: Profile | undefined,
  environmentToken: string | undefined,
): ResolvedConnection {
  return {
    ...base,
    ...(profileName ? { profileName } : {}),
    ...(profile ? { credentialRef: profile.credentialRef, profile } : {}),
    ...(environmentToken ? { environmentToken } : {}),
  };
}

export function resolveConnection(
  options: ConnectionOptions,
  environment: NodeJS.ProcessEnv,
  config: CliConfig,
): ResolvedConnection {
  const environmentToken = environment.SAG_TOKEN?.trim() || undefined;
  const edition = selectedEdition(environment);
  if (edition) {
    if (options.profile !== undefined || options.url !== undefined || environment.SAG_PROFILE !== undefined ||
        environment.SAG_URL !== undefined || environmentToken) {
      throw new CliError("CONFIG_CONFLICT", "An edition cannot use a separate profile, URL or token", {
        exitCode: exitCodes.configConflict,
      });
    }
    // Ignore the user's current profile. discoverLocalOrigin verifies the local export first.
    return { url: "", source: "local-probe", edition };
  }
  // Never interpret an empty selector expanded by an agent as "use the default account".
  if (options.profile === "" || options.url === "" ||
      (!options.url && !options.profile && environment.SAG_PROFILE === "")) {
    throw new CliError("INVALID_ARGUMENT", "The selected SAG profile or URL is empty", {
      exitCode: exitCodes.invalidArgument,
    });
  }
  if (environmentToken && (options.profile || environment.SAG_PROFILE)) {
    throw new CliError(
      "CONFIG_CONFLICT",
      "SAG_TOKEN conflicts with a selected SAG profile",
      {
        exitCode: exitCodes.configConflict,
        hint: "Unset SAG_TOKEN to use the selected profile's authorization.",
      },
    );
  }
  if (!options.url && !options.profile && environment.SAG_PROFILE && environment.SAG_URL) {
    throw new CliError(
      "CONFIG_CONFLICT",
      "SAG_PROFILE and SAG_URL select different connection sources",
      {
        exitCode: exitCodes.configConflict,
        hint: "Set only one of SAG_PROFILE and SAG_URL, or select a profile with --profile.",
      },
    );
  }

  if (options.url) {
    const profileName = options.profile
      ? validateProfileName(options.profile)
      : undefined;
    const profile = profileName ? profileOrThrow(config, profileName) : undefined;
    const endpoint = parseConnectionUrl(options.url);
    if (
      profile &&
      (endpoint.url !== normalizeOrigin(profile.url) ||
        (endpoint.apiBasePath !== undefined &&
          endpoint.apiBasePath !== (profile.apiBasePath ?? "/api/v1")))
    )
      throw new CliError(
        "CONFIG_CONFLICT",
        "Explicit URL differs from the selected profile endpoint",
        { exitCode: exitCodes.configConflict },
      );
    return withOptionalFields(
      { ...endpoint, source: "explicit-url" },
      profileName,
      profile,
      environmentToken,
    );
  }

  if (options.profile) {
    const profileName = validateProfileName(options.profile);
    const profile = profileOrThrow(config, profileName);
    return withOptionalFields(
      { url: normalizeOrigin(profile.url), source: "explicit-profile" },
      profileName,
      profile,
      environmentToken,
    );
  }

  if (environment.SAG_URL) {
    return withOptionalFields(
      {
        ...parseConnectionUrl(environment.SAG_URL),
        source: "environment-url",
      },
      undefined,
      undefined,
      environmentToken,
    );
  }

  if (environment.SAG_PROFILE) {
    const profileName = validateProfileName(environment.SAG_PROFILE);
    const profile = profileOrThrow(config, profileName);
    return withOptionalFields(
      { url: normalizeOrigin(profile.url), source: "environment-profile" },
      profileName,
      profile,
      environmentToken,
    );
  }

  if (config.currentProfile) {
    const profileName = config.currentProfile;
    const profile = profileOrThrow(config, profileName);
    return withOptionalFields(
      { url: normalizeOrigin(profile.url), source: "current-profile" },
      profileName,
      profile,
      environmentToken,
    );
  }

  return withOptionalFields(
    { url: "http://127.0.0.1:8000", source: "local-probe" },
    undefined,
    undefined,
    environmentToken,
  );
}

export function parseApiBasePath(value: string): string {
  try {
    return normalizeApiBasePath(value);
  } catch {
    throw new CliError("INVALID_ARGUMENT", "Invalid SAG API prefix", {
      exitCode: exitCodes.invalidArgument,
    });
  }
}

/** Retain an explicit API prefix while keeping legacy origin normalization stable. */
export function parseConnectionUrl(input: string): {
  url: string;
  apiBasePath?: string;
} {
  let parsed: URL;
  try {
    parsed = new URL(input);
  } catch {
    throw new CliError("INVALID_ARGUMENT", "Invalid SAG URL", {
      exitCode: exitCodes.invalidArgument,
    });
  }
  if (
    parsed.pathname.endsWith("/client/v1/api") ||
    parsed.pathname.endsWith("/client/v1/api/") ||
    (!STRIPPED_PATHS.has(parsed.pathname) && /\/api\/v1\/?$/u.test(parsed.pathname))
  ) {
    const apiBasePath = parseApiBasePath(parsed.pathname);
    // Validate credentials/query before stripping the API path.
    parsed.pathname = "/";
    return { url: normalizeOrigin(parsed.toString()), apiBasePath };
  }
  return { url: normalizeOrigin(input) };
}
