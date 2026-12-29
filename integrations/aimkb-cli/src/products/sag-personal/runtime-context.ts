import { createHash } from "node:crypto";
import { PersonalSessionClient } from "@zleap-ai/sag-sdk/personal";
import type { CredentialStore } from "../../shared/credentials/store.js";
import { CliError, exitCodes } from "../../shared/cli/errors.js";
import { toPersonalCliError, type SagClientOptions } from "./knowledge/client.js";
import { isLoopback } from "./knowledge/local-api.js";
import { createLocalWriteChannel, detectLoginMode } from "./knowledge/local-write.js";
import { discoverLocalOrigin } from "./profile/discovery.js";
import { emptyConfig } from "./profile/schema.js";
import type { ConfigStore } from "./profile/store.js";
import { personalToken, requireKeychain } from "./authentication/auth.js";
import {
  CredentialSessionStore,
  FileSessionStore,
} from "./authentication/session-store.js";
import {
  editionLauncher,
  resolveConnection,
  type ConnectionOptions,
  type ResolvedConnection,
} from "./profile/resolve.js";
export interface RuntimeContext<TClient> extends ReturnType<typeof createLocalWriteChannel> {
  connection: ResolvedConnection;
  credentialRef: string;
  token?: string;
  client: TClient;
  clientOptions: SagClientOptions;
  session?: PersonalSessionClient;
}
function directCredentialRef(endpoint: string): string {
  return `sag-cli/direct-${createHash("sha256").update(endpoint).digest("hex").slice(0, 16)}`;
}

// A personal connection belongs to one origin and API. Reuse the existing
// direct-login key for local SAG. Never import a desktop or connector token.
async function discoverSession(connection: ResolvedConnection, environment: NodeJS.ProcessEnv) {
  if (connection.profile || connection.apiBasePath) return;
  if (connection.source === "local-probe") connection.url = await discoverLocalOrigin(environment, connection.edition);
  if (connection.environmentToken || !isLoopback(connection.url)) return;
  try {
    connection.detectedMode = await detectLoginMode({ origin: connection.url, timeoutMs: 5000 });
    connection.apiBasePath = connection.detectedMode === "password" ? "/client/v1/api" : "/api/v1";
  } catch (error) {
    throw toPersonalCliError(error);
  }
}

export function loginHint(connection: ResolvedConnection) {
  const launcher = editionLauncher(connection);
  if (launcher) return "Use " + launcher + " auth login" + (connection.detectedMode === "password"
    ? " and approve this device in the same edition." : " --name <existing-user-name>.");
  const target = connection.source === "explicit-url" ? " --url " + connection.url : "";
  return connection.detectedMode === "password"
    ? "Run aimkb auth login" + target + " and approve this device in AIM-KB."
    : "Run aimkb auth login" + target + " with your exact existing user name.";
}

export async function createRuntimeContext<TClient>(input: {
  options: ConnectionOptions;
  purpose?: "login" | "status" | "logout" | "doctor";
  verificationUri?: string;
  environment: NodeJS.ProcessEnv;
  configStore: ConfigStore;
  credentialStore: CredentialStore;
  createClient(options: SagClientOptions): TClient;
}): Promise<RuntimeContext<TClient>> {
  const connection = resolveConnection(
    input.options,
    input.environment,
    input.environment.AIM_EDITION_ID === undefined ? await input.configStore.load() : emptyConfig(),
  );
  if (connection.edition && input.verificationUri !== undefined &&
      input.verificationUri !== input.environment.SAG_CLIENT_WEB_URL) {
    throw new CliError("CONFIG_CONFLICT", "An edition cannot use a different device approval URL", {
      exitCode: exitCodes.configConflict,
    });
  }
  // Auto-detection would otherwise issue requests before the login storage check.
  if (input.purpose === "login" && !connection.profile && !connection.apiBasePath && !connection.environmentToken)
    requireKeychain(input.credentialStore, !!connection.edition);
  await discoverSession(connection, input.environment);
  const profile = connection.profile;
  const apiBasePath = connection.apiBasePath ?? profile?.apiBasePath ?? "/api/v1";
  const edition = connection.edition;
  const endpoint = apiBasePath === "/api/v1" ? connection.url : connection.url + apiBasePath;
  const credentialRef =
    connection.credentialRef ??
    directCredentialRef(edition === undefined ? endpoint :
      JSON.stringify([edition.id, input.environment.SAG_DSH_CONNECTION_FILE, endpoint]));
  const clientOptions: SagClientOptions = {
    origin: connection.url,
    apiBasePath,
    ...(profile?.timeouts
      ? {
          timeoutMs: profile.timeouts.connectionMs,
          retrievalTimeoutMs: profile.timeouts.retrievalMs,
          uploadTimeoutMs: profile.timeouts.uploadMs,
          jobWaitTimeoutMs: profile.timeouts.jobWaitMs,
        }
      : {}),
  };
  let token = connection.environmentToken;
  let session: PersonalSessionClient | undefined;
  if (!token && (profile?.authMode === "device" || connection.detectedMode === "password")) {
    clientOptions.diagnosticCredentials = new Set<string>();
    const store =
      profile?.credentialStore === "file"
        ? new FileSessionStore(profile.sessionFile!)
        : new CredentialSessionStore(input.credentialStore, credentialRef, connection.url + apiBasePath);
    const verificationUri = input.verificationUri ?? profile?.webUrl;
    session = new PersonalSessionClient({
      ...clientOptions,
      store,
      ...(verificationUri ? { verificationUri } : {}),
    });
    clientOptions.token = () => session!.accessToken();
  } else if (!input.purpose || input.purpose === "doctor") {
    // Login and status validate the credential they actually use. Logout must
    // still be able to remove a bad credential without sending it anywhere.
    token ??= (await input.credentialStore.get(credentialRef, personalToken)) ?? undefined;
    if (token) clientOptions.token = personalToken(token);
  }
  if (connection.detectedMode && !input.purpose && !token) {
    try {
      if (!(await session?.status())?.authenticated)
        throw new CliError("AUTH_REQUIRED", "AIM-KB sign-in required. " + loginHint(connection), {
          exitCode: exitCodes.authRequired,
        });
    } catch (error) {
      throw toPersonalCliError(error);
    }
  }
  return {
    connection,
    credentialRef,
    ...(token ? { token } : {}),
    ...(session ? { session } : {}),
    clientOptions,
    client: input.createClient(clientOptions),
    ...createLocalWriteChannel(connection, clientOptions, input.credentialStore.kind, input.configStore.filePath),
  };
}
