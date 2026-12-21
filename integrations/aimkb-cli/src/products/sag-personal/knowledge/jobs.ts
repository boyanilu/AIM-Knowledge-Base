import { setTimeout as delay } from "node:timers/promises";
import {
  SagClient, type SagClientOptions, type SagDocument, type SagJob, type PersonalJobWaitOptions,
} from "@zleap-ai/sag-sdk/personal";
import { CliError, exitCodes } from "../../../shared/cli/errors.js";
import { MAX_TIMEOUT_MS } from "../profile/schema.js";
import { toPersonalCliError } from "./client.js";
import { isApiId, isLoopback } from "./local-api.js";
import { ingestFailure } from "./ingest.js";
import { imageProgress, readProcessDocument, reprocessFailure, restartHint } from "./reprocess.js";

type Target = {
  jobId?: string;
  sourceId?: string;
  documentId?: string;
  deletion?: boolean;
  operationKey?: string;
};
type Observation = { job: SagJob; document?: never } | { document: SagDocument; job?: never };

const invalid = (message: string) =>
  new CliError("INVALID_ARGUMENT", message, { exitCode: exitCodes.invalidArgument });
const incompatible = () => new CliError("INVALID_RESPONSE", "Unexpected SAG task response", {
  exitCode: exitCodes.internalError,
});

export function milliseconds(value: number | string) {
  const ms = Number(value);
  if ((typeof value === "string" && !/^\d+$/u.test(value)) ||
      !Number.isSafeInteger(ms) || ms < 1 || ms > MAX_TIMEOUT_MS)
    throw invalid(`Expected 1–${MAX_TIMEOUT_MS} milliseconds`);
  return ms;
}

export function waitSettings(options: SagClientOptions, flags: PersonalJobWaitOptions) {
  return {
    timeoutMs: milliseconds(flags.timeoutMs ?? options.jobWaitTimeoutMs ?? 300_000),
    intervalMs: milliseconds(flags.intervalMs ?? 1_000),
  };
}

function validId(value: string, options: SagClientOptions) {
  return value === value.trim() && isApiId(value, options.apiBasePath)
    && value !== options.token && !options.diagnosticCredentials?.has(value);
}

function checks(target: Target) {
  const commands: string[] = [];
  // Only insert single safe arguments into copyable shell commands.
  const safe = (v?: string) => v && /^[a-zA-Z0-9_][a-zA-Z0-9_-]*$/u.test(v);
  if (safe(target.jobId)) commands.push("aimkb job get " + target.jobId + " --json");
  if (safe(target.sourceId)) {
    commands.push(!target.deletion && safe(target.documentId)
      ? "aimkb document status " + target.documentId + " --source " + target.sourceId + " --json"
      : "aimkb document list --source " + target.sourceId + " --json");
  }
  return commands;
}

function progress(last?: Observation) {
  const status = last?.job?.status;
  const doc = last?.document;
  // An older publication can remain visible during reprocessing, even on failure.
  const available = doc?.has_publication === false ? false
    : doc?.status === "ready" && doc.has_publication === true ? true : null;
  return {
    jobFinished: status === undefined ? null : status === "succeeded" || status === "failed",
    knowledgeAvailable: available,
  };
}

function trackingError(
  error: unknown, target: Target, last: Observation | undefined, submitted: boolean, waiting: boolean,
) {
  const mapped = toPersonalCliError(error);
  const accepted = submitted || !!last ? true : null;
  const locator = {
    ...target,
    sourceId: target.sourceId ?? last?.job?.source_id ?? undefined,
    documentId: target.documentId ?? last?.job?.document_id ?? undefined,
    deletion: target.deletion || last?.job?.type === "delete_document",
  };
  const commands = checks(locator);
  const status = mapped.code === "INVALID_RESPONSE" ? "unknown"
    : last?.job?.status ?? last?.document?.status ?? "unknown";
  const stage = target.jobId ? (waiting ? "job_wait" : "job_get") : "document_wait";
  const message = mapped.code === "INVALID_RESPONSE" ? "Unknown task state or incompatible response. Tracking stopped."
    : mapped.code === "AUTH_REQUIRED" || mapped.code === "AUTH_EXPIRED" ? "Sign in to check task status."
    : mapped.code === "PERMISSION_DENIED" ? "This account cannot read the requested status."
    : mapped.code === "RESOURCE_NOT_FOUND" ? "The requested task or document was not found."
    : mapped.message;
  const hint = [
    accepted ? "Request accepted. Do not resubmit." : "Submission not verified.",
    ...(last ? ["Last verified state " + (last.job?.status ?? last.document?.status) + "."] : []),
    ...commands,
    ...(!locator.sourceId ? ["Check the original document or operation key with the authorized profile."] : []),
  ].join("\n");
  return new CliError(mapped.code, message, {
    exitCode: mapped.exitCode, ...mapped.metadata, hint,
    details: {
      ...mapped.metadata.details, stage, accepted, status, ...progress(last),
      ...locator, checks: commands,
      ...(last?.job ? { job: last.job } : {}),
      ...(last?.document ? { documentStatus: last.document.status } : {}),
    },
  });
}

// The SDK validates each GET and resolves both API prefixes and credentials.
// One overall deadline covers every response body and every sleep. Validate the
// returned IDs on each poll, not just on the final state.
async function observe(
  options: SagClientOptions, target: Target, flags: PersonalJobWaitOptions,
  waiting: boolean, submitted: boolean, reprocess?: "local" | "device",
) {
  const client = new SagClient(options);
  const { timeoutMs, intervalMs } = waitSettings(options, flags);
  const deadline = waiting ? AbortSignal.timeout(timeoutMs) : undefined;
  const signal = deadline && flags.signal ? AbortSignal.any([flags.signal, deadline]) : deadline ?? flags.signal;
  let last: Observation | undefined;
  let checked: Awaited<ReturnType<typeof readProcessDocument>> | undefined;
  let checkingDocument = false;
  try {
    const { jobId, sourceId, documentId } = target;
    if (!jobId && (!sourceId || !documentId)) throw incompatible();
    for (const id of [jobId, sourceId, documentId]) {
      if (id !== undefined && !validId(id, options)) throw incompatible();
    }
    for (;;) {
      signal?.throwIfAborted();
      if (jobId) {
        const job = await client.getJob(jobId, { signal });
        if (job.id !== jobId || (reprocess && job.type !== "process_document") || (sourceId && job.source_id !== sourceId)
          || (target.deletion && job.type !== "delete_document")
          || (documentId && job.document_id !== documentId
            && !(target.deletion && job.status === "succeeded" && job.document_id === null))) {
          throw incompatible();
        }
        last = { job: (reprocess || target.deletion) && job.error ? { ...job, error: "[withheld]" } : job };
      } else {
        const document = await client.getDocument(sourceId!, documentId!, { signal });
        if (document.id !== documentId || document.source_id !== sourceId) throw incompatible();
        last = { document };
      }
      signal?.throwIfAborted();
      const state = last.job?.status ?? last.document!.status;
      if (reprocess === "local" && last.job && sourceId && documentId
        && (state === "paused" || state === "succeeded" || state === "failed")) {
        // One document check shares the original deadline. A previous publication
        // may survive a paused or failed job and does not prove a new publication.
        checkingDocument = true;
        checked = await readProcessDocument(client, { sourceId, documentId }, signal);
        signal?.throwIfAborted();
        checkingDocument = false;
        if (state !== "failed") return {
          ...last, accepted: true, jobFinished: state === "succeeded", document: checked,
          knowledgeAvailable: checked.has_publication === false ? false
            : state === "succeeded" && checked.status === "ready" ? checked.has_publication : null,
          ...(checked.processing_stage === "waiting_confirmation" ? { restartRequired: true, hint: restartHint } : {}),
        };
      }
      if (!waiting || state === "paused" || state === "succeeded" || state === "ready") {
        return { ...last, accepted: true, ...progress(last) };
      }
      if (state === "failed" || state === "delete_failed") {
        throw new CliError("PROCESSING_FAILED", jobId ? "SAG job failed" : "Document processing failed", {
          exitCode: exitCodes.documentNotReady,
        });
      }
      if (!["queued", "running", "pending", "loading", "extracting", "pausing", "deleting"].includes(state))
        throw incompatible();
      await delay(intervalMs, undefined, { signal });
    }
  } catch (error) {
    const reason = flags.signal?.aborted
      ? new CliError("REQUEST_CANCELLED", "Task tracking cancelled", { exitCode: exitCodes.interrupted })
      : deadline?.aborted
        ? new CliError("REQUEST_TIMEOUT", "Task wait deadline exceeded", { exitCode: exitCodes.networkUnreachable })
        : error;
    const failure = trackingError(reason, target, last, submitted, waiting);
    if (!reprocess) throw failure;
    const safe = reprocessFailure(failure);
    if (!checkingDocument && !checked) throw safe;
    const message = checked?.status === "failed" && checked.error_stage
      ? safe.message + " (document error stage: " + checked.error_stage + ")" : safe.message;
    throw new CliError(safe.code, message, {
      exitCode: safe.exitCode, hint: safe.hint, status: safe.metadata.status,
      details: {
        ...safe.metadata.details, stage: checkingDocument ? "document_check" : "job_wait",
        ...(checked ? { document: checked } : {}),
      },
    });
  }
}

export async function queryJob(
  options: SagClientOptions, id: string, waiting: boolean, flags: PersonalJobWaitOptions,
) {
  if (!options.apiBasePath?.endsWith("/client/v1/api") && !isLoopback(options.origin))
    throw invalid("Job queries require a local SAG service or a client-v1 connection");
  const jobId = id.trim();
  if (!validId(jobId, options)) throw invalid("Invalid job ID");
  const { job, ...outcome } = await observe(options, { jobId }, flags, waiting, false);
  // Keep the original job fields at the top level for existing consumers.
  return { ...job, ...outcome };
}

// Consume a confirmed receipt only. This code cannot invoke the original write.
export async function waitForSubmission(
  options: SagClientOptions, receipt: Record<string, unknown>, flags: PersonalJobWaitOptions,
  requested: { sourceId?: string; documentId?: string; deletion?: boolean; reprocess?: boolean } = {},
) {
  const field = (key: string) => typeof receipt[key] === "string" ? receipt[key] : undefined;
  const isJob = "attempts" in receipt && !!field("type");
  const jobId = field("jobId") ?? field("job_id") ?? (isJob ? field("id") : undefined);
  const sourceId = field("sourceId") ?? field("source_id");
  const documentId = field("documentId") ?? field("document_id") ?? (isJob ? undefined : field("id"));
  const operationKey = field("operationKey");
  const target = {
    jobId, operationKey, deletion: requested.deletion ?? field("type") === "delete_document",
    sourceId: requested.sourceId ?? sourceId, documentId: requested.documentId ?? documentId,
  };
  if ((sourceId && sourceId !== target.sourceId) || (documentId && documentId !== target.documentId)) {
    throw trackingError(incompatible(), { ...requested, operationKey }, undefined, true, true);
  }
  const ingest = receipt.operation === "documents.ingest";
  const reprocess = receipt.operation === "documents.reprocess" ? "local" : requested.reprocess ? "device" : undefined;
  const observed = await observe(options, target, flags, true, true, reprocess).catch(error => {
    throw ingest ? ingestFailure(toPersonalCliError(error)) : error;
  });
  // The SDK passes through extra document fields. Avoid returning a text preview,
  // a title-derived filename or a worker's diagnostic on the local ingest path.
  if (ingest && observed.document) {
    const { id, source_id, status, progress, has_publication } = observed.document;
    return { ...receipt, ...observed, document: {
      id, source_id, status, progress, has_publication, ...imageProgress.parse(observed.document),
    } };
  }
  if (ingest && observed.job?.error) {
    return { ...receipt, ...observed, job: { ...observed.job, error: "[withheld]" } };
  }
  return { ...receipt, ...observed };
}
