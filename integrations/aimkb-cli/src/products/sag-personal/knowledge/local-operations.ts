import { createHash, randomUUID } from "node:crypto";
import { mkdir, readFile } from "node:fs/promises";
import path from "node:path";
import { isDeepStrictEqual } from "node:util";
import { z } from "zod";
import { CliError, exitCodes } from "../../../shared/cli/errors.js";
import { withFileLock } from "../authentication/session-store.js";
import { operationDigest, operationKeySchema, rejectedSubmission, saveJournal } from "./operation-store.js";
import type { LocalWriteRequest } from "./local-write.js";
import type { LocalUpload } from "./local-upload.js";
import { processReceipt, restartCode, restartInfo, restartRequired } from "./reprocess.js";
import { deleteReceipt } from "./delete.js";

// Only request fingerprints and resource locators belong in this file. Never
// serialize a request, server response, error object, filename or credential.
const id = z.string().regex(/^[A-Za-z0-9_-]+$/u);
const hash = z.string().regex(/^[0-9a-f]{64}$/u);
export const documentStatus = z.enum([
  "pending", "loading", "extracting", "pausing", "paused", "deleting", "delete_failed", "ready", "failed",
]);
const receipt = z.strictObject({
  id, source_id: id.nullish(), document_id: id.nullish(), job_id: id.nullish(), status: documentStatus.optional(),
});
const result = z.union([
  z.strictObject({ outcome: z.literal("unknown") }),
  z.strictObject({ outcome: z.literal("failed"), httpStatus: rejectedSubmission, expired: z.literal(true).optional() }),
  // Only this explicit restart challenge establishes that no replacement was
  // accepted. Other 409 responses still have an unknown outcome.
  z.strictObject({
    outcome: z.literal("failed"), httpStatus: z.literal(409), problemCode: z.literal(restartCode),
    inputUnavailable: z.literal(true).optional(),
  }),
  z.strictObject({
    outcome: z.literal("confirmed"), httpStatus: z.union([z.literal(200), z.literal(201), z.literal(202)]),
    receipt: z.union([receipt, processReceipt.strict(), deleteReceipt.strict()]),
  }),
]);
const record = z.strictObject({
  key: operationKeySchema,
  owner: hash, digest: hash, createdAt: z.string(),
  operation: z.enum(["sources.create", "documents.upload", "documents.ingest", "documents.reprocess", "documents.delete"]),
  sourceId: id.optional(), documentId: id.optional(), result,
});
const journal = z.strictObject({ version: z.literal(1), entries: z.array(record) });
type Entry = z.infer<typeof record>;
type Result = Entry["result"];

async function fingerprint(request: LocalWriteRequest, signal?: AbortSignal) {
  if (request.operation !== "documents.upload") return operationDigest(request);
  const { file, ...target } = request;
  const content = createHash("sha256");
  for await (const chunk of file.stream()) {
    if (signal?.aborted) throw new CancelledBeforeFetch();
    content.update(chunk);
  }
  return operationDigest({ ...target, name: file.name, type: file.type, size: file.size, sha256: content.digest("hex") });
}

const unavailable = () => new CliError("CONFIG_CONFLICT", "Local operation journal is invalid or unavailable", {
  exitCode: exitCodes.configConflict,
  hint: "Preserve the original journal. Inspect the target before any new write.",
});
export class CancelledBeforeFetch extends CliError {
  constructor() {
    super("REQUEST_CANCELLED", "SAG request was cancelled", { exitCode: exitCodes.interrupted });
  }
}

async function load(file: string): Promise<z.infer<typeof journal>> {
  try {
    const state = journal.parse(JSON.parse(await readFile(file, "utf8")));
    if (new Set(state.entries.map(entry => entry.key)).size !== state.entries.length) throw unavailable();
    return state;
  } catch (error) {
    if ((error as NodeJS.ErrnoException).code === "ENOENT") return { version: 1, entries: [] };
    throw unavailable();
  }
}

// Lock only the durable transitions. Never keep a lock across a remote call.
async function update(file: string, change: (entries: Entry[]) => { entry: Entry; changed: boolean }) {
  try {
    await mkdir(path.dirname(file), { recursive: true, mode: 0o700 });
    return await withFileLock(file, async () => {
      const state = await load(file);
      const mutation = change(state.entries);
      if (mutation.changed) await saveJournal(file, journal.parse(state));
      return mutation;
    }, unavailable);
  } catch (error) {
    if (error instanceof CliError) throw error;
    throw unavailable();
  }
}

function describe(command: string, entry: Entry) {
  const { key, operation, result } = entry;
  const saved = result.outcome === "confirmed" ? result.receipt : undefined;
  const create = operation === "sources.create";
  const job = operation === "documents.reprocess" || operation === "documents.delete";
  const sourceId = create ? saved?.id : entry.sourceId;
  const documentId = job ? entry.documentId : create ? undefined : saved?.id;
  const jobId = job ? saved?.id : saved && "job_id" in saved ? saved.job_id : undefined;
  const restart = "problemCode" in result ? restartInfo(result.inputUnavailable) : undefined;
  const cli = command + " ";
  const target = !sourceId ? "source list"
    : create ? "source get " + sourceId
    : !documentId || operation === "documents.delete" ? "document list --source " + sourceId
    : "document status " + documentId + " --source " + sourceId;
  const checks = [cli + "operation get " + key + " --json", cli + target + " --json"];
  if (jobId) checks.push(cli + "job get " + jobId + " --json");
  return {
    operationKey: key, operation, outcome: result.outcome,
    ...(saved && !create ? { accepted: true, jobFinished: null, knowledgeAvailable: null } : {}),
    ...(result.outcome === "unknown" ? {} : { httpStatus: result.httpStatus }),
    ...restart,
    ...saved, ...(sourceId ? { sourceId } : {}), ...(documentId ? { documentId } : {}),
    ...(jobId ? { jobId, jobCheck: "GET /api/v1/jobs/" + jobId } : {}),
    checks,
    hint: restart ? restart.hint : result.outcome === "unknown"
      ? "Outcome unknown. Do not resubmit. No server operation lookup is available. Inspect the target with " + checks[1]
      : result.outcome === "failed" ? "The service rejected this submission. The same key will not resubmit it."
      : "Submission confirmed. Check any background processing separately.",
  };
}

function failure(command: string, entry: Entry, cause?: CliError) {
  const view = describe(command, entry);
  if (view.restartRequired) return restartRequired(view, 409);
  const unknown = entry.result.outcome === "unknown";
  const status = cause?.metadata.status ?? view.httpStatus;
  let reason = "";
  if (entry.operation === "sources.create") {
    reason = status === 409 ? " (source conflict, check the source list)"
      : status === 403 ? " (no permission to create a source)"
      : status === 401 ? " (sign in again)"
      : cause?.code === "REQUEST_TIMEOUT" ? " (creation request timed out)" : "";
  } else if (entry.operation === "documents.ingest") {
    reason = status === 403 ? " (no permission to ingest into this source)"
      : status === 404 ? " (target source not found)"
      : status === 400 || status === 422 ? " (text or message validation failed)"
      : cause?.code === "REQUEST_TIMEOUT" ? " (ingestion timed out)"
      : cause?.code === "NETWORK_UNREACHABLE" ? " (ingestion connection interrupted)" : "";
  } else if (entry.operation === "documents.upload") {
    reason = status === 403 ? " (no permission to upload to this source)"
      : status === 413 ? " (file too large)" : status === 415 ? " (unsupported file type)"
      : status === 422 ? " (upload validation failed)"
      : cause?.code === "REQUEST_TIMEOUT" ? " (upload timed out)"
      : cause?.code === "NETWORK_UNREACHABLE" ? " (upload connection interrupted)" : "";
  }
  return new CliError(cause?.code ?? (unknown ? "SERVICE_NOT_READY" : "INVALID_ARGUMENT"),
    (unknown ? "Local write outcome is unknown" : "Local write was rejected") + reason, {
      exitCode: cause?.exitCode ?? (unknown ? exitCodes.serviceNotReady : exitCodes.invalidArgument),
      status, details: entry.operation === "documents.reprocess" || entry.operation === "documents.delete"
        ? { ...view, stage: "write" } : view,
      hint: view.hint + " Check the journal with " + view.checks[0],
    });
}

export async function getLocalRecord(file: string, owner: string, key: string, command: string) {
  const entry = (await load(file)).entries.find(item => item.key === key && item.owner === owner);
  if (!entry) throw new CliError("RESOURCE_NOT_FOUND", "No local operation record for this service and user", {
    exitCode: exitCodes.resourceNotFound, details: { outcome: "unknown" },
    hint: "Local SAG cannot look up an operation key on the server. Check the original profile, journal and target. Do not resubmit.",
  });
  return describe(command, entry);
}

export async function submitLocal(
  file: string, owner: string, request: LocalWriteRequest, key: string | undefined,
  signal: AbortSignal | undefined, dispatch: () => Promise<{ httpStatus: number; receipt: unknown }>,
  rejectionError: (status: number) => CliError,
  { command, checkNew, disk }: { command: string; checkNew?: () => Promise<void>; disk?: LocalUpload },
) {
  const digest = await fingerprint(request, signal);
  function lookup(entries: Entry[]) {
    if (signal?.aborted) throw new CancelledBeforeFetch();
    const previous = entries.filter(item => item.owner === owner && item.digest === digest).at(-1);
    const existing = key ? entries.find(item => item.key === key) : previous;
    if (existing) {
      if (existing.owner !== owner || existing.operation !== request.operation || existing.digest !== digest) {
        throw new CliError("CONFIG_CONFLICT", "Operation key belongs to a different service, user, target or input", {
          exitCode: exitCodes.configConflict,
        });
      }
      return existing;
    }
    if (previous?.result.outcome === "unknown") throw failure(command, previous);
    if (request.operation === "documents.delete" && previous?.result.outcome === "confirmed")
      throw new CliError("CONFIG_CONFLICT", "Deletion already accepted under a different key", {
        exitCode: exitCodes.configConflict, details: describe(command, previous),
        hint: "Check the original operation and cleanup job. Do not submit another deletion.",
      });
  }
  // A replay must consult its receipt before checking for a name collision.
  // A failed read must not leave an unknown write. Recheck under the journal lock.
  const replay = checkNew && lookup((await load(file)).entries);
  if (checkNew && !replay) await checkNew();
  const { entry, changed: claimed } = await update(file, entries => {
    // Another process may have held the journal lock since the file was read.
    disk?.assertUnchanged();
    const existing = lookup(entries);
    if (existing) return { entry: existing, changed: false };
    if (replay) throw unavailable();
    const entry: Entry = {
      key: key ?? randomUUID(), owner, digest, operation: request.operation, createdAt: new Date().toISOString(),
      ...("sourceId" in request ? { sourceId: request.sourceId } : {}),
      ...("documentId" in request ? { documentId: request.documentId } : {}),
      result: { outcome: "unknown" },
    };
    entries.push(entry);
    return { entry, changed: true };
  });

  if (!claimed) {
    if (entry.result.outcome === "confirmed") return describe(command, entry);
    if (entry.result.outcome === "unknown") throw failure(command, entry);
    if ("problemCode" in entry.result) throw failure(command, entry);
    throw failure(command, entry, entry.result.expired
      ? new CliError("AUTH_EXPIRED", "Expired session", { exitCode: exitCodes.authRequired })
      : rejectionError(entry.result.httpStatus));
  }

  // Replace or remove only our original unknown claim, under the same lock.
  function finishClaim(next: Result | null) {
    return update(file, entries => {
      const index = entries.findIndex(item => item.key === entry.key);
      const current = entries[index];
      if (!isDeepStrictEqual(current, entry)) throw unavailable();
      if (next === null) entries.splice(index, 1);
      else current.result = next;
      return { entry: current, changed: true };
    });
  }

  // The durable initial state is unknown even if the process exits immediately.
  // A lost response, 5xx or lease conflict (409) may follow a successful commit.
  let next: Result;
  let error: CliError | undefined;
  try {
    next = result.parse({ outcome: "confirmed", ...await dispatch() });
  } catch (cause) {
    if (cause instanceof CancelledBeforeFetch) {
      await finishClaim(null);
      throw cause;
    }
    error = cause instanceof CliError ? cause : undefined;
    if (request.operation === "documents.reprocess" && error?.metadata.status === 409
      && error.metadata.problemCode === restartCode) {
      next = {
        outcome: "failed", httpStatus: 409, problemCode: restartCode,
        ...(error.metadata.details?.inputUnavailable === true ? { inputUnavailable: true } : {}),
      };
    } else {
      const refused = rejectedSubmission.safeParse(error?.metadata.status);
      if (!refused.success) throw failure(command, entry, error);
      next = { outcome: "failed", httpStatus: refused.data, ...(error?.code === "AUTH_EXPIRED" ? { expired: true } : {}) };
    }
  }
  try {
    await finishClaim(next);
  } catch {
    // The caller may still have the only copy of a valid receipt.
    const view = describe(command, { ...entry, result: next });
    throw new CliError("CONFIG_CONFLICT", "Could not persist the local submission result", {
      exitCode: exitCodes.configConflict, details: { ...view, journalUpdated: false },
      hint: "Keep this receipt. Do not resubmit. Verify the target with " + view.checks[1],
    });
  }
  const finished = { ...entry, result: next };
  if (next.outcome === "failed") throw failure(command, finished, error);
  return describe(command, finished);
}
