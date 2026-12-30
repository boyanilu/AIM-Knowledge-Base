import { SagSdkError } from "@zleap-ai/sag-sdk";
import {
  SagClient as SdkSagClient,
  normalizeApiBasePath,
  normalizeSagOrigin,
  summarizeDocuments,
  type SagClientOptions,
  type SagDocument,
  type SagEntityContext,
  type SagGrepResponse,
  type SagOutline,
  type SagReadResponse,
  type SagReady,
  type SagRoot,
  type SagSource,
  type SagUser,
  type SagCapabilities,
  type SagSearchResponse,
  type SearchInput,
  type DocumentStatus,
  type SourceStatus,
  type SourceCreate,
  type SourceUpdate,
  type DocumentIngest,
  type PersonalWriteOptions,
  type PersonalJobWaitOptions,
  type PersonalReprocessOptions,
} from "@zleap-ai/sag-sdk/personal";

import { CliError, exitCodes, type CliErrorCode } from "../../../shared/cli/errors.js";
import { isRecord } from "../../../shared/output/human.js";
import { isAvailableSource } from "./source.js";

export type { SagClientOptions, SearchInput };

type SectionId = "source_id" | "chunk_id";
type Section = SagSearchResponse["sections"][number];
type SearchSection = Omit<Section, SectionId> & Partial<Pick<Section, SectionId>>;

// SDK 0.3.0 infers publication from processing status. The API can publish
// text before image indexing or retain a publication during a replacement.
function searchable(doc: SagDocument) {
  if (doc.status === "deleting" || doc.status === "delete_failed") return false;
  return doc.has_publication === undefined ? doc.status === "ready" : doc.has_publication === true;
}

function allPublished(docs: CountedDocument[]) {
  return docs.length > 0 && docs.every(doc => doc.status !== "unknown" && searchable(doc));
}

const documentCounts = {
  pending: 0, loading: 0, extracting: 0, pausing: 0, paused: 0, ready: 0, failed: 0, deleting: 0, delete_failed: 0,
} satisfies Record<SagDocument["status"], number>;
type CountedDocument = SagDocument | { status: "unknown" };

function sourceDocumentCounts(docs: CountedDocument[]) {
  const counts = { ...documentCounts, unknown: 0 };
  for (const { status } of docs) counts[Object.hasOwn(documentCounts, status) ? status : "unknown"]++;
  return { total: docs.length, ...counts };
}

/** CLI compatibility adapter for the independently published SDK. */
export class SagClient {
  readonly #sdk: SdkSagClient;
  readonly #options: SagClientOptions;

  constructor(options: SagClientOptions) {
    this.#options = options;
    this.#sdk = new SdkSagClient(options);
  }

  root(): Promise<SagRoot> {
    return this.#call(() => this.#sdk.root());
  }

  ready(): Promise<SagReady> {
    return this.#call(() => this.#sdk.ready());
  }

  capabilities(): Promise<SagCapabilities> {
    return this.#call(() => this.#sdk.capabilities());
  }

  me(): Promise<SagUser> {
    return this.#call(() => this.#sdk.me());
  }

  login(name: string): Promise<{ accessToken: string; user: SagUser }> {
    return this.#call(() => this.#sdk.login(name));
  }

  listSources(): Promise<SagSource[]> {
    return this.#call(() => this.#sdk.listSources());
  }

  getSource(sourceId: string): Promise<SagSource> {
    return this.#call(() => this.#sdk.getSource(sourceId));
  }

  listDocuments(sourceId: string): Promise<SagDocument[]>;
  listDocuments(sourceId: string, mode: "counts"): Promise<CountedDocument[]>;
  listDocuments(sourceId: string, mode?: "counts"): Promise<CountedDocument[]> {
    return mode === "counts" ? this.#documentsForCounts(sourceId) : this.#call(() => this.#sdk.listDocuments(sourceId));
  }

  getDocument(sourceId: string, documentId: string): Promise<SagDocument> {
    return this.#call(() => this.#sdk.getDocument(sourceId, documentId));
  }

  async search(input: SearchInput) {
    // SDK 0.3.0 requires both nullable ID keys. For older responses use null
    // during validation only, then restore absent keys on the same rows.
    const omitted: [number, SectionId][] = [];
    const send = this.#options.fetchImplementation ?? fetch;
    const sdk = new SdkSagClient({
      ...this.#options,
      async fetchImplementation(url, init) {
        const response = await send(url, init);
        if (!response.ok) return response;
        const data: unknown = await response.clone().json().catch(() => null);
        if (!isRecord(data) || !Array.isArray(data.sections)) return response;
        data.sections.forEach((section, index) => {
          if (!isRecord(section)) return;
          for (const key of ["source_id", "chunk_id"] as const) {
            if (!Object.hasOwn(section, key)) {
              omitted.push([index, key]);
              section[key] = null;
            }
          }
        });
        if (!omitted.length) return response;
        return Response.json(data, { status: response.status, headers: response.headers });
      },
    });
    const result = await this.#call(() => sdk.search(input));
    const sections: SearchSection[] = result.sections;
    for (const [index, key] of omitted) delete sections[index][key];
    return { ...result, sections };
  }

  outline(sourceId: string, documentId: string): Promise<SagOutline> {
    return this.#call(() => this.#sdk.outline(sourceId, documentId));
  }

  grep(sourceId: string, pattern: string, limit?: number): Promise<SagGrepResponse> {
    return this.#call(() => this.#sdk.grep(sourceId, pattern, limit));
  }

  readDocument(
    sourceId: string,
    documentId: string,
    offset?: number,
    limit?: number,
  ): Promise<SagReadResponse> {
    return this.#call(() =>
      this.#sdk.readDocument(sourceId, documentId, offset, limit),
    );
  }

  getEntityContext(sourceId: string, name: string): Promise<SagEntityContext> {
    if (!name.includes("/")) return this.#call(() => this.#sdk.getEntityContext(sourceId, name));
    // ASGI decodes %2F before route matching. Keep the SDK's session, timeout
    // and schema validation while sending the entity name as a query field.
    const base = normalizeSagOrigin(this.#options.origin) + normalizeApiBasePath(this.#options.apiBasePath);
    const entities = base + "/sources/" + encodeURIComponent(sourceId.trim()) + "/entities/";
    const expected = entities + encodeURIComponent(name.trim()) + "/context";
    const send = this.#options.fetchImplementation ?? fetch;
    const sdk = new SdkSagClient({
      ...this.#options,
      fetchImplementation(url, init) {
        if (String(url) !== expected || init?.method !== "GET") throw new Error("Unexpected SDK entity request");
        return send(entities + "context?" + new URLSearchParams({ name: name.trim() }), init);
      },
    });
    return this.#call(() => sdk.getEntityContext(sourceId, name));
  }

  async documentStatus(sourceId: string, documentId?: string): Promise<DocumentStatus> {
    if (documentId !== undefined) {
      const document = await this.getDocument(sourceId, documentId);
      return { mode: "document", document, searchable: searchable(document) };
    }
    const docs = await this.listDocuments(sourceId);
    return { mode: "source", sourceId: sourceId.trim(), ...summarizeDocuments(docs), searchable: allPublished(docs) };
  }
  // The SDK has a closed status enum. For counts only, set aside documents
  // in new states, retaining SDK validation for all other response fields.
  async #documentsForCounts(sourceId: string): Promise<CountedDocument[]> {
    const unknown = new Set<number>();
    const send = this.#options.fetchImplementation ?? fetch;
    const sdk = new SdkSagClient({
      ...this.#options,
      async fetchImplementation(url, init) {
        const response = await send(url, init);
        if (!response.ok) return response;
        const docs: unknown = await response.clone().json().catch(() => null);
        if (!Array.isArray(docs)) return response;
        docs.forEach((doc, index) => {
          if (isRecord(doc) && typeof doc.status === "string" && doc.status.trim() &&
              !Object.hasOwn(documentCounts, doc.status)) {
            unknown.add(index);
            doc.status = "failed"; // Validation only. Never exposed as a failed document.
          }
        });
        return unknown.size ? Response.json(docs, { headers: response.headers }) : response;
      },
    });
    const docs = await this.#call(() => sdk.listDocuments(sourceId));
    return docs.map((doc, index) => unknown.has(index) ? { status: "unknown" } : doc);
  }

  async sourceStatus(sourceId?: string): Promise<SourceStatus> {
    if (sourceId !== undefined) {
      const [source, docs] = await Promise.all([this.getSource(sourceId), this.listDocuments(sourceId, "counts")]);
      return { source, documents: {
        ...sourceDocumentCounts(docs), searchable: isAvailableSource(source) && allPublished(docs),
      } };
    }
    const sources = await this.listSources();
    const statuses: Extract<SourceStatus, { total: number }>["statuses"] = { active: 0, paused: 0, error: 0 };
    for (const { status } of sources) statuses[status] = (statuses[status] ?? 0) + 1;
    const groups = await Promise.all(sources.map(source => this.listDocuments(source.id, "counts")));
    return {
      total: sources.length, statuses, documents: sourceDocumentCounts(groups.flat()),
      searchableSources: groups.filter((docs, i) => isAvailableSource(sources[i]!) && allPublished(docs)).length,
    };
  }

  clientInfo() {
    return this.#call(() => this.#sdk.clientInfo());
  }
  currentSession() {
    return this.#call(() => this.#sdk.currentSession());
  }
  createSource(input: SourceCreate, options: PersonalWriteOptions) {
    return this.#call(() => this.#sdk.createSource(input, options));
  }
  updateSource(source: string, input: SourceUpdate, options: PersonalWriteOptions) {
    return this.#call(() => this.#sdk.updateSource(source, input, options));
  }
  deleteSource(source: string, options: PersonalWriteOptions) {
    return this.#call(() => this.#sdk.deleteSource(source, options));
  }
  syncSource(source: string, options: PersonalWriteOptions) {
    return this.#call(() => this.#sdk.syncSource(source, options));
  }
  uploadDocument(source: string, file: string, options: PersonalWriteOptions) {
    return this.#call(() => this.#sdk.uploadDocument(source, file, options));
  }
  ingestDocument(source: string, input: DocumentIngest, options: PersonalWriteOptions) {
    return this.#call(() => this.#sdk.ingestDocument(source, input, options));
  }
  reprocessDocument(
    source: string,
    document: string,
    options: PersonalReprocessOptions,
  ) {
    return this.#call(() => this.#sdk.reprocessDocument(source, document, options));
  }
  pauseDocument(source: string, document: string, options: PersonalWriteOptions) {
    return this.#call(() => this.#sdk.pauseDocument(source, document, options));
  }
  resumeDocument(source: string, document: string, options: PersonalWriteOptions) {
    return this.#call(() => this.#sdk.resumeDocument(source, document, options));
  }
  deleteDocument(source: string, document: string, options: PersonalWriteOptions) {
    return this.#call(() => this.#sdk.deleteDocument(source, document, options));
  }
  getJob(job: string) {
    return this.#call(() => this.#sdk.getJob(job));
  }
  getOperation(key: string) {
    return this.#call(() => this.#sdk.getOperation(key));
  }
  waitForJob(job: string, options: PersonalJobWaitOptions = {}) {
    return this.#call(() => this.#sdk.waitForJob(job, options));
  }

  async #call<T>(operation: () => Promise<T>): Promise<T> {
    try {
      return await operation();
    } catch (error) {
      throw toPersonalCliError(error);
    }
  }
}

export function toPersonalCliError(error: unknown): CliError {
  if (error instanceof CliError) return error;
  if (!(error instanceof SagSdkError)) {
    return new CliError("INTERNAL_ERROR", "Unexpected internal error", {
      cause: error,
      exitCode: exitCodes.internalError,
    });
  }
  const exitCode =
    error.code === "REQUEST_CANCELLED"
      ? exitCodes.interrupted
      : error.code === "REQUEST_TIMEOUT" || error.code === "RATE_LIMITED"
        ? exitCodes.networkUnreachable
        : error.code === "CONFIG_CONFLICT"
          ? exitCodes.configConflict
          : error.code === "PROCESSING_FAILED"
            ? exitCodes.documentNotReady
            : error.code === "AUTH_EXPIRED"
              ? exitCodes.authRequired
              : error.code === "AUTH_REQUIRED"
                ? exitCodes.authRequired
                : error.code === "PERMISSION_DENIED"
                  ? exitCodes.permissionDenied
                  : error.code === "RESOURCE_NOT_FOUND"
                    ? exitCodes.resourceNotFound
                    : error.code === "DOCUMENT_NOT_READY"
                      ? exitCodes.documentNotReady
                      : error.code === "SERVICE_NOT_READY"
                        ? exitCodes.serviceNotReady
                        : error.code === "NETWORK_UNREACHABLE"
                          ? exitCodes.networkUnreachable
                          : [
                                "INVALID_ARGUMENT",
                                "FILE_NOT_FOUND",
                                "FILE_CHANGED",
                                "FILE_TOO_LARGE",
                                "UNSUPPORTED_FILE_TYPE",
                              ].includes(error.code)
                            ? exitCodes.invalidArgument
                            : exitCodes.internalError;
  return new CliError(error.code as CliErrorCode, error.message, {
    ...(exitCode === exitCodes.authRequired
      ? { hint: (process.env.AIM_EDITION_ID === undefined
          ? "Run aimkb auth login for the same SAG connection."
          : "Run auth login with the same edition launcher, --api-port, --web-port and --data-home.")
          + " Check any pending operation before retrying." }
      : {}),
    ...(error.status === undefined ? {} : { status: error.status }),
    ...(error.requestId ? { requestId: error.requestId } : {}),
    ...(error.problemCode ? { problemCode: error.problemCode } : {}),
    ...(error.retryAfter ? { retryAfter: error.retryAfter } : {}),
    ...(error.details ? { details: error.details } : {}),
    exitCode,
  });
}
