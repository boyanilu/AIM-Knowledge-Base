import { CliError, exitCodes } from "../../../shared/cli/errors.js";
import type { RuntimeContext } from "../runtime-context.js";
import type { SagClient, SagClientOptions } from "./client.js";
import { getLocalJson, isApiId, isLoopback } from "./local-api.js";
import { isAvailableSource, listSources } from "./source.js";

export type { DocumentStatusTotals } from "@zleap-ai/sag-sdk/personal";

// Read only the non-secret local descriptor. The capabilities summary hides
// stale defaults, which must not be confused with an unconfigured default.
async function configuredSource(options: SagClientOptions): Promise<string | undefined> {
  if (options.apiBasePath?.endsWith("/client/v1/api") || !isLoopback(options.origin)) return;
  let id: unknown;
  try {
    id = (await getLocalJson(options, "/system/dsh")).defaultSourceId;
  } catch (error) {
    // Older services may not expose this optional route. Denials, timeouts
    // and server failures are not evidence that there is no default.
    if (error instanceof CliError && (error.metadata.status === 404 || error.metadata.status === 405)) return;
    throw error;
  }
  if (id === undefined || id === null) return;
  if (typeof id !== "string" || !isApiId(id.trim(), options.apiBasePath)) {
    throw new CliError("INVALID_RESPONSE", "Invalid default source ID from SAG", {
      exitCode: exitCodes.internalError, hint: "Choose a source explicitly with --source <source-id>.",
    });
  }
  return id.trim();
}

// Only document list/get/status opt in. Explicit IDs retain the direct SDK
// read, including for identities allowed to read a document but not list sources.
export async function selectDocumentSource(
  context: RuntimeContext<SagClient>, explicit?: string, documentId?: string,
): Promise<string> {
  const { clientOptions: options } = context;
  if (documentId !== undefined && !isApiId(documentId.trim(), options.apiBasePath)) {
    throw new CliError("INVALID_ARGUMENT", "Invalid document ID", { exitCode: exitCodes.invalidArgument });
  }
  if (explicit !== undefined) {
    const id = explicit.trim();
    if (!isApiId(id, options.apiBasePath)) {
      throw new CliError("INVALID_ARGUMENT", "Expected a valid non-blank --source ID", {
        exitCode: exitCodes.invalidArgument,
      });
    }
    return id;
  }

  const candidates = (await listSources(context.client)).filter(isAvailableSource);
  if (!candidates.length) {
    throw new CliError("RESOURCE_NOT_FOUND", "No available knowledge sources for this identity", {
      exitCode: exitCodes.resourceNotFound,
      hint: "Run aimkb source list to check access, or ask the owner to grant access to a source.",
    });
  }
  const secrets = [...(options.diagnosticCredentials ?? [])];
  if (context.token) secrets.push(context.token);
  if (candidates.some(({ id }) => id !== id.trim() || !isApiId(id, options.apiBasePath)
    || secrets.some(secret => secret && id.includes(secret)))) {
    throw new CliError("INVALID_RESPONSE", "Invalid ID in SAG source list", { exitCode: exitCodes.internalError });
  }

  const selected = await configuredSource(options);
  if (selected !== undefined) {
    if (candidates.some(source => source.id === selected)) return selected;
    throw new CliError("RESOURCE_NOT_FOUND", "The configured default source is unavailable to this identity", {
      exitCode: exitCodes.resourceNotFound,
      hint: "Run aimkb source list and specify an available --source <source-id>.",
    });
  }
  if (candidates.length === 1) return candidates[0].id;

  const choices = candidates.map(({ id, name }) => {
    let label = name.replace(/[\p{Cc}\u2028\u2029]+/gu, " ").trim();
    for (const secret of secrets) if (secret) label = label.replaceAll(secret, "[REDACTED]");
    return { id, name: label };
  });
  throw new CliError("INVALID_ARGUMENT", "Multiple sources available. Specify --source <source-id>.", {
    exitCode: exitCodes.invalidArgument,
    hint: choices.map(({ id, name }) => name ? name + " (" + id + ")" : id).join(", "),
    details: { candidates: choices },
  });
}

export type DocumentClient = Pick<
  SagClient,
  "listDocuments" | "getDocument" | "documentStatus"
>;
export function listDocuments(client: DocumentClient, sourceId: string) {
  return client.listDocuments(sourceId);
}
export function getDocument(
  client: DocumentClient,
  sourceId: string,
  documentId: string,
) {
  return client.getDocument(sourceId, documentId);
}
export function documentStatus(
  client: DocumentClient,
  sourceId: string,
  documentId?: string,
) {
  return client.documentStatus(sourceId, documentId);
}
