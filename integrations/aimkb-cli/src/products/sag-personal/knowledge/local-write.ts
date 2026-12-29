import { mkdir } from "node:fs/promises";
import path from "node:path";
import { SagSdkError } from "@zleap-ai/sag-sdk";
import { CliError, exitCodes } from "../../../shared/cli/errors.js";
import { operationDigest, validateOperationKey } from "./operation-store.js";
import { CancelledBeforeFetch, getLocalRecord, submitLocal, documentStatus } from "./local-operations.js";
import { ingestFields } from "./ingest.js";
import { LocalUpload, prepareLocalUpload } from "./local-upload.js";
import { withFileLock } from "../authentication/session-store.js";
import { checkSourceName } from "./local-source.js";
import { checkReprocess, restartCode, verifyProcessJob } from "./reprocess.js";
import { SagClient } from "@zleap-ai/sag-sdk/personal";
import { approveDocumentDelete, DeleteDeclined, reviewDeletion, verifyDeleteReceipt, type DeleteApproval } from "./delete.js";
import { z } from "zod";
import { editionLauncher, isProfileCredentialRef, type ResolvedConnection } from "../profile/resolve.js";
import { toPersonalCliError, type SagClientOptions } from "./client.js";
import { httpError, isLoopback } from "./local-api.js";
import { waitForSubmission, waitSettings } from "./jobs.js";

// Use the configured local endpoint. Never scan for a running service.
const api = "/api/v1";
export function usesLocalProfile(connection: ResolvedConnection) {
  return (connection.profile?.authMode === "legacy" || connection.detectedMode === "local")
    && !connection.environmentToken && isLoopback(connection.url);
}

const id = z.string().regex(/^[A-Za-z0-9_-]+$/u);
const documentIds = { sourceId: id, documentId: id };
const requestSchema = z.discriminatedUnion("operation", [
  z.strictObject({
    operation: z.literal("sources.create"),
    name: z.string().trim().min(1).refine(name => [...name].length <= 200), description: z.string().optional(),
  }),
  z.strictObject({
    operation: z.literal("documents.upload"), sourceId: id,
    file: z.custom<File | LocalUpload>(value => value instanceof File || value instanceof LocalUpload),
  }),
  z.strictObject({
    operation: z.literal("documents.ingest"), sourceId: id, ...ingestFields,
  }).refine(input => (input.text !== undefined) !== (input.messages !== undefined)),
  z.strictObject({ operation: z.literal("documents.reprocess"), ...documentIds }),
  z.strictObject({ operation: z.literal("documents.delete"), ...documentIds }),
]);
type WriteInput = z.infer<typeof requestSchema>;
export type LocalWriteRequest = Exclude<WriteInput, { operation: "documents.upload" }>
  | { operation: "documents.upload"; sourceId: string; file: File };

interface Route {
  method: "GET" | "POST" | "DELETE";
  path: string;
  status: number;
  body?: string | FormData;
}

// Callers cannot supply a URL, HTTP method, headers, other connectors or raw JSON.
function routeFor(request: LocalWriteRequest): Route {
  const sources = api + "/sources";
  if (request.operation === "sources.create") {
    const body = { name: request.name, description: request.description ?? "", connector_kind: "file_upload", config: {} };
    return { method: "POST", path: sources, status: 201, body: JSON.stringify(body) };
  }
  const documents = sources + "/" + request.sourceId + "/documents";
  switch (request.operation) {
    case "documents.upload": {
      const body = new FormData();
      body.append("file", request.file);
      return { method: "POST", path: documents, status: 201, body };
    }
    case "documents.ingest":
      return {
        method: "POST", path: documents + "/ingest", status: 201,
        body: JSON.stringify({ text: request.text, title: request.title, messages: request.messages }),
      };
    case "documents.reprocess":
      // Local restarts require explicit confirmation in the AIM-KB UI, as in dsh-kg.
      return { method: "POST", path: documents + "/" + request.documentId + "/reprocess", status: 200 };
    case "documents.delete":
      return { method: "DELETE", path: documents + "/" + request.documentId, status: 202 };
  }
}

function trustedProfile(
  connection: ResolvedConnection, options: SagClientOptions, store: string, lookup: boolean,
) {
  const { profile, profileName, source } = connection;
  const named = profile && profileName && isProfileCredentialRef(profileName, connection.credentialRef)
    && profile.credentialRef === connection.credentialRef && profile.credentialStore === "keychain"
    && profile.url === connection.url && profile.apiBasePath === api
    && ["explicit-profile", "environment-profile", "current-profile"].includes(source);
  const automatic = !profile && !profileName && connection.detectedMode === "local";
  if ((!named && !automatic) || !usesLocalProfile(connection) || store !== "keychain"
    || options.origin !== connection.url || options.apiBasePath !== api) {
    // Preserve the previous exit code for operation get on unsupported profiles.
    throw new SagSdkError(lookup ? "INVALID_ARGUMENT" : "CONFIG_CONFLICT",
      "Local SAG requires /api/v1 and a personal system keychain session");
  }
  // Pin recovery commands to the original loopback origin even if the desktop
  // publishes a different port or a new default profile is created later.
  return editionLauncher(connection) ?? (profileName ? "aimkb --profile " + profileName : "aimkb --url " + connection.url);
}

export function trustedUserToken(token: SagClientOptions["token"]) {
  // /auth/me verifies the user. A DSH connector token can resolve to the
  // server's default user and must never substitute for a personal session.
  if (typeof token !== "string" || !/^[A-Za-z0-9._~+/-]+=*$/u.test(token) || token.startsWith("sag_local_")) {
    throw new SagSdkError("AUTH_REQUIRED", "A saved SAG user session is required");
  }
  return token;
}

async function responseError(response: Response, route: Route) {
  const { status } = response;
  // Only interpret known problem codes. Never echo bodies, error text, headers
  // or confirmation tokens from this endpoint into CLI diagnostics.
  if (status === 409 && route.method === "POST" && route.path.endsWith("/reprocess")) {
    const data = await response.json().catch(() => null);
    if (data?.error?.code === restartCode)
      return new SagSdkError("DOCUMENT_NOT_READY", "Document restart required", {
        status, problemCode: restartCode, details: { inputUnavailable: data.error.restart_reason === "resume_input_unavailable" },
      });
  }
  if (status === 401) {
    const data = await response.json().catch(() => null);
    const code = data?.error?.code ?? data?.code ?? data?.error;
    if (["expired_token", "invalid_grant", "revoked"].includes(code)) {
      return new SagSdkError("AUTH_EXPIRED", "SAG user session expired or revoked", { status });
    }
  }
  return writeHttpError(status);
}

function writeHttpError(status: number) {
  if (status === 413) return new SagSdkError("FILE_TOO_LARGE", "SAG upload too large", { status });
  if (status === 415) return new SagSdkError("UNSUPPORTED_FILE_TYPE", "Unsupported SAG upload", { status });
  if (status === 409) return new SagSdkError("DOCUMENT_NOT_READY", "SAG operation conflict", { status });
  if (status === 400 || status === 422) return new SagSdkError("INVALID_ARGUMENT", "SAG rejected the request", { status });
  return httpError(status);
}

async function send(
  options: SagClientOptions, route: Route, token?: string, cancellation?: AbortSignal,
) {
  const upload = route.body instanceof FormData;
  const timeout = AbortSignal.timeout(upload ? options.uploadTimeoutMs ?? 120_000 : options.timeoutMs ?? 15_000);
  const signal = cancellation ? AbortSignal.any([cancellation, timeout]) : timeout;
  // Only this check can prove that the write has not reached fetch.
  if (cancellation?.aborted) throw new CancelledBeforeFetch();
  let response: Response | undefined;
  try {
    signal.throwIfAborted();
    response = await (options.fetchImplementation ?? fetch)(options.origin + route.path, {
      method: route.method, redirect: "manual", signal, body: route.body,
      headers: {
        Accept: "application/json",
        ...(token ? { Authorization: "Bearer " + token } : {}),
        ...(typeof route.body === "string" ? { "Content-Type": "application/json" } : {}),
      },
    });
    if (!response.ok) throw await responseError(response, route);
    if (response.status !== route.status || response.redirected) {
      throw new SagSdkError("INVALID_RESPONSE", "Unexpected local SAG response status");
    }
    const data: unknown = await response.json();
    signal.throwIfAborted();
    return data;
  } catch (error) {
    if (cancellation?.aborted) throw new SagSdkError("REQUEST_CANCELLED", "SAG request was cancelled");
    if (timeout.aborted) throw new SagSdkError("REQUEST_TIMEOUT", "SAG request deadline exceeded");
    if (error instanceof SagSdkError) throw error;
    if (error instanceof SyntaxError) throw new SagSdkError("INVALID_RESPONSE", "Invalid local SAG response");
    throw new SagSdkError("NETWORK_UNREACHABLE", "Local SAG request failed");
  } finally {
    if (response?.body && !response.body.locked) await response.body.cancel().catch(() => {});
  }
}

// SAG and AIM have different release numbers. Check only the service and
// the API fields this channel consumes. Each operation verifies its own receipt.
const root = z.object({ name: z.literal("SAG") });
const authStatus = z.object({ mode: z.enum(["local", "password"]) });
const user = z.object({ id: z.string().min(1).regex(/\S/u), name: z.unknown().optional() });
const receipt = z.object({ id, source_id: id.nullish(), document_id: id.nullish(), job_id: id.nullish() });

export async function detectLoginMode(options: SagClientOptions, signal?: AbortSignal) {
  const get = (path: string) => send(options, { method: "GET", path, status: 200 }, undefined, signal);
  if (!root.safeParse(await get("/")).success)
    throw new SagSdkError("CONFIG_CONFLICT", "The selected endpoint did not identify itself as SAG");
  const status = authStatus.safeParse(await get(api + "/auth/status"));
  if (!status.success)
    throw new SagSdkError("CONFIG_CONFLICT", "Unrecognized local SAG authentication mode");
  return status.data.mode;
}

async function verifyLocalLogin(connection: ResolvedConnection, options: SagClientOptions, signal?: AbortSignal) {
  if ((connection.detectedMode ?? await detectLoginMode(options, signal)) === "password")
    throw new SagSdkError("CONFIG_CONFLICT",
      "This SAG uses password login. Authorize a separate profile with --auth-mode device.");
}

async function verifiedUser(options: SagClientOptions, token: string, signal?: AbortSignal) {
  const me = user.safeParse(await send(options, { method: "GET", path: api + "/auth/me", status: 200 }, token, signal));
  if (!me.success) throw new SagSdkError("INVALID_RESPONSE", "Could not verify the local SAG user");
  return me.data;
}

// A legacy name login may rename the server's default local user. Never infer
// this name from the host or try another mode if the selected login fails.
export async function loginLocalProfile(
  connection: ResolvedConnection, options: SagClientOptions, store: string, name: string,
) {
  try {
    trustedProfile(connection, options, store, false);
    await verifyLocalLogin(connection, options);
    const result = await new SagClient({ ...options, token: undefined }).login(name);
    const accessToken = trustedUserToken(result.accessToken);
    const current = await verifiedUser(options, accessToken);
    if (current.id !== result.user.id || result.user.name !== name ||
        (typeof current.name === "string" && current.name !== name))
      throw new SagSdkError("INVALID_RESPONSE", "Local SAG returned a different user");
    return { accessToken, user: result.user };
  } catch (error) {
    throw toPersonalCliError(error);
  }
}

function readReceipt(request: LocalWriteRequest, data: unknown) {
  if (request.operation === "sources.create") {
    const source = z.object({
      id, name: z.literal(request.name).optional(), connector_kind: z.literal("file_upload").optional(),
      source_type: z.literal("document").optional(),
    }).safeParse(data);
    if (!source.success) throw new SagSdkError("INVALID_RESPONSE", "Invalid local source receipt");
    return { id: source.data.id };
  }
  if (request.operation === "documents.reprocess") return verifyProcessJob(data, request);
  if (request.operation === "documents.delete") return verifyDeleteReceipt(data, request);
  const result = receipt.extend({ status: documentStatus.optional() }).safeParse(data);
  if (!result.success || result.data.source_id !== request.sourceId) {
    throw new SagSdkError("INVALID_RESPONSE", "Invalid local SAG write receipt");
  }
  return result.data;
}

// Local operation keys have no server-side lookup. Authenticate before accessing
// this user's journal, even on a retry. Never reuse the device operation store.
export function createLocalWriteChannel(
  connection: ResolvedConnection, options: SagClientOptions, store: string, configFile: string,
) {
  async function identify(signal?: AbortSignal, lookup = false) {
    const command = trustedProfile(connection, options, store, lookup);
    const token = trustedUserToken(options.token);
    await verifyLocalLogin(connection, options, signal);
    const me = await verifiedUser(options, token, signal);
    const file = path.join(path.dirname(path.resolve(configFile)), "local-operations.json");
    const owner = operationDigest({ endpoint: options.origin + api, profile: connection.profileName ?? null, user: me.id });
    return { file, owner, token, command };
  }

  async function getLocalOperation(key: string) {
    validateOperationKey(key, [typeof options.token === "string" ? options.token : undefined]);
    const hint = "No server operation lookup on legacy connections. Use the original SAG profile, user and journal.";
    try {
      const { file, owner, command } = await identify(undefined, true);
      return await getLocalRecord(file, owner, key, command);
    } catch (error) {
      const mapped = toPersonalCliError(error);
      if (mapped.hint) throw mapped;
      throw new CliError(mapped.code, mapped.message, {
        ...mapped.metadata, exitCode: mapped.exitCode, hint,
      });
    }
  }

  async function localWrite(
    input: WriteInput, flags: AbortSignal | {
      operationKey?: string; signal?: AbortSignal; wait?: boolean; timeoutMs?: number; intervalMs?: number;
      approveDelete?: DeleteApproval;
    } = {},
  ) {
    try {
      const settings = flags instanceof AbortSignal ? { signal: flags } : flags;
      const { operationKey, signal, approveDelete } = settings;
      if (input?.operation === "documents.delete" && typeof approveDelete !== "function")
        throw new SagSdkError("INVALID_ARGUMENT", "Explicit approval is required to delete one document");
      if (settings.wait) waitSettings(options, settings);
      const parsed = requestSchema.safeParse(input);
      if (!parsed.success) throw new SagSdkError("INVALID_ARGUMENT", input?.operation === "sources.create"
        ? "Expected a file source with a name of 1–200 characters after trimming"
        : "Unsupported or invalid local write");
      const candidate = parsed.data;
      if (operationKey !== undefined) {
        validateOperationKey(operationKey, [typeof options.token === "string" ? options.token : undefined]);
        if (operationKey.startsWith("-")) throw new SagSdkError("INVALID_ARGUMENT", "Invalid local operation key");
      }
      const { file, owner, token, command } = await identify(signal);
      const disk = candidate.operation === "documents.upload" && candidate.file instanceof LocalUpload
        ? candidate.file : undefined;
      const request: LocalWriteRequest = candidate.operation === "documents.upload"
        ? { ...candidate, file: await prepareLocalUpload(options, candidate.file, signal) } : candidate;
      const route = routeFor(request);
      let names: { filename: string; sourceName: string } | undefined;
      const checkNew = request.operation === "sources.create"
        ? () => checkSourceName(options, request.name, command, signal)
        : request.operation === "documents.reprocess"
          ? async () => {
              const retry = await checkReprocess(options, request, signal);
              if (retry) route.body = JSON.stringify(retry);
            }
          : request.operation === "documents.delete" && approveDelete ? async () => {
              names = await approveDocumentDelete(new SagClient(options), request, approveDelete, signal);
            } : undefined;
      const submit = () => submitLocal(file, owner, request, operationKey, signal, async () => {
        try {
          const data = await send(options, route, token, signal);
          return { httpStatus: route.status, receipt: readReceipt(request, data) };
        } catch (error) {
          throw toPersonalCliError(error);
        }
      }, status => toPersonalCliError(writeHttpError(status)), { command, checkNew, disk });
      if (request.operation === "sources.create") {
        // The backend permits duplicate names. Serialize only same-name creates
        // sharing this configuration, independently of the short journal lock.
        const lock = file + ".source-" + operationDigest(request.name);
        const unavailable = () => new CliError("CONFIG_CONFLICT",
          "Cannot acquire the local source name lock. Check existing sources before retrying.",
          { exitCode: exitCodes.configConflict });
        // A first-time user can authorize without ever creating a config file.
        await mkdir(path.dirname(file), { recursive: true, mode: 0o700 }).catch(() => { throw unavailable(); });
        return await withFileLock(lock, submit, unavailable);
      }
      const saved = await submit();
      if (request.operation === "documents.delete")
        return await reviewDeletion(options, request, { ...saved, ...names }, settings);
      if (!settings.wait) return saved;
      return await waitForSubmission(options, saved, settings, {
        sourceId: request.sourceId, documentId: "documentId" in request ? request.documentId : undefined,
        deletion: false,
      });
    } catch (error) {
      if (error instanceof DeleteDeclined) return { cancelled: true };
      throw toPersonalCliError(error);
    }
  }
  return { localWrite, getLocalOperation };
}
