import { CliError } from "../../../shared/cli/errors.js";
import { isRecord } from "../../../shared/output/human.js";
import { toPersonalCliError, type SagClient } from "../knowledge/client.js";
import { getLocalJson, isLoopback } from "../knowledge/local-api.js";
import { disabledMessage, editionSearchStrategies } from "../knowledge/search.js";
import { isAvailableSource } from "../knowledge/source.js";
import type { RuntimeContext } from "../runtime-context.js";

type Context = RuntimeContext<Pick<SagClient, "listSources" | "capabilities">>;
type Fields = Record<string, unknown>;

// This inventory describes the CLI surface corresponding to the connector's
// operations, not access grants. "knowledge.read" maps to "aimkb read-chunk".
const commonCli = {
  // SDK 0.3.0 inspectPersonalUpload limits regular files independently of the server.
  clientV1UploadMaxMiB: 25,
  implemented: [
    "sources.list", "sources.create", "knowledge.search", "knowledge.read",
    "documents.list", "documents.get", "documents.upload", "documents.ingest", "documents.reprocess", "documents.delete",
  ],
  clientV1Only: [] as string[],
  notImplemented: [] as string[],
};

async function probe(read: () => Promise<Fields>) {
  try {
    return { status: "available", data: await read() };
  } catch (error) {
    const { code, metadata } = toPersonalCliError(error);
    const status = metadata.status === 404 || metadata.status === 405 ? "missing"
      : code === "PERMISSION_DENIED" ? "permission_denied"
      : code === "AUTH_REQUIRED" || code === "AUTH_EXPIRED" ? "auth_required"
      : code === "REQUEST_TIMEOUT" ? "timeout"
      : code === "INVALID_RESPONSE" ? "invalid_response"
      : "unavailable";
    return { status, data: {} as Fields };
  }
}

function mb(value: unknown) {
  return typeof value === "number" && Number.isFinite(value) && value >= 0 ? value : null;
}

// Both capability documents are extensible. Only project public fields.
function publicFields(context: Context) {
  const secrets = [...(context.clientOptions.diagnosticCredentials ?? [])];
  if (context.token) secrets.push(context.token);
  function identifier(value: unknown) {
    if (typeof value !== "string" || !/^[a-z0-9_.-]{1,128}$/iu.test(value)) return null;
    if (/^(?:sk-|eyJ)|authorization|access[_-]?token|refresh[_-]?token/iu.test(value)) return null;
    return secrets.some((secret) => secret && value.includes(secret)) ? null : value;
  }
  function names(value: unknown) {
    return Array.isArray(value) && value.every((name) => identifier(name) !== null)
      ? value as string[] : null;
  }
  function disabled(value: unknown) {
    if (!isRecord(value)) return null;
    return Object.fromEntries(Object.entries(value)
      .filter(([name]) => identifier(name) !== null)
      .map(([name, item]) => {
        const reason = isRecord(item) ? identifier(item.reason) : null;
        return [name, { reason, message: disabledMessage(reason) }] as const;
      }));
  }
  return { identifier, names, disabled };
}

export async function queryCapabilities(context: Context) {
  const { client, clientOptions: options } = context;
  const { edition } = context.connection;
  const cli = {
    ...commonCli,
    searchStrategies: editionSearchStrategies(edition),
    implemented: edition?.features.includes("pcd")
      ? [...commonCli.implemented, "knowledge.search.pcd"] : commonCli.implemented,
  };
  const mode = options.apiBasePath?.endsWith("/client/v1/api") ? "client-v1" : "legacy";
  // This authenticated read is common to both protocols. No connector lookup
  // until it succeeds, and no fallback to another identity or API prefix.
  const sources = await client.listSources().catch((error: unknown) => {
    const { code, exitCode, metadata, hint } = toPersonalCliError(error);
    const status = code === "REQUEST_TIMEOUT" ? "timeout"
      : code === "NETWORK_UNREACHABLE" ? "unreachable"
      : metadata.status ? "reachable" : "unknown";
    throw new CliError(code, "SAG " + mode + " source list failed (" + code + ")", {
      exitCode,
      ...(code === "AUTH_REQUIRED" || code === "AUTH_EXPIRED" ? { hint } : {}),
      ...(metadata.status !== undefined ? { status: metadata.status } : {}),
      details: {
        mode, status, sourceCount: null,
        permissions: { "sources.list": code === "PERMISSION_DENIED" ? "denied" : "unknown" },
      },
    });
  });
  const candidates = sources.filter(isAvailableSource);
  // The client-v1 allowlist has no system routes. A protocol handshake would
  // not supply the missing business capabilities or prove any additional grant.
  const unsupported = { status: "unsupported", data: {} as Fields };
  const [server, connector] = await Promise.all([
    mode === "legacy" ? probe(() => client.capabilities()) : unsupported,
    mode !== "legacy" ? unsupported
      : !isLoopback(options.origin) ? { status: "not_local", data: {} as Fields }
      : probe(() => getLocalJson(options, "/system/dsh")),
  ]);

  const { identifier, names, disabled } = publicFields(context);
  const info = server.data;
  // Older local servers can still advertise a strategy absent from the selected profile.
  let defaultStrategy = identifier(info.search_strategy);
  let searchStrategies = names(info.search_strategies);
  const disabledStrategies = disabled(info.search_strategies_disabled);
  if (!cli.searchStrategies.includes("multi_jev")) {
    if (defaultStrategy === "multi_jev") defaultStrategy = null;
    searchStrategies = searchStrategies?.filter(name => name !== "multi_jev") ?? null;
    if (disabledStrategies) delete disabledStrategies.multi_jev;
  }
  const dsh = connector.data;
  const upload = isRecord(dsh.upload) ? dsh.upload : {};
  const capabilities = names(dsh.capabilities);
  const defaultId = identifier(dsh.defaultSourceId);
  const defaultSourceStatus = dsh.defaultSourceId === null ? "unset"
    : defaultId === null ? "unknown"
    : candidates.some((source) => source.id === defaultId) ? "available" : "unavailable";
  const operations = new Set([
    ...cli.implemented, ...cli.clientV1Only, ...cli.notImplemented, ...(capabilities ?? []),
  ]);
  return {
    status: "connected", mode,
    ...(edition ? { edition: edition.id, product: edition.web, features: edition.features } : {}),
    sourceCount: sources.length,
    searchableSourceCount: candidates.length,
    server: {
      status: server.status,
      defaultStrategy, searchStrategies, disabledStrategies,
      imageEmbeddingEnabled: typeof info.image_embedding_enabled === "boolean"
        ? info.image_embedding_enabled : null,
      upload: { maxMb: mb(info.max_upload_mb), extensions: names(info.allowed_upload_exts) },
    },
    connector: {
      status: connector.status,
      defaultSourceStatus,
      defaultSourceId: defaultSourceStatus === "available" ? defaultId : null,
      capabilities,
      upload: { maxMb: mb(upload.maxMb), extensions: names(upload.extensions) },
    },
    permissions: Object.fromEntries(
      [...operations].map((name) => [name, name === "sources.list" ? "allowed" : "unknown"]),
    ),
    cli,
  };
}

export type CapabilitiesReport = Awaited<ReturnType<typeof queryCapabilities>>;
