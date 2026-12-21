import { SagClient, type SagClientOptions, type PersonalJobWaitOptions } from "@zleap-ai/sag-sdk/personal";
import { z } from "zod";
import { CliError, exitCodes } from "../../../shared/cli/errors.js";
import { toPersonalCliError } from "./client.js";
import { waitForSubmission, waitSettings } from "./jobs.js";
import { processReceipt } from "./reprocess.js";

type Target = { sourceId: string; documentId: string };
export type DeleteApproval = (message: string) => Promise<boolean>;
export class DeleteDeclined extends Error {}

// Both a synchronous metadata cleanup and a completed background job may
// legitimately have lost the foreign key. An omitted field is never enough.
export const deleteReceipt = processReceipt.extend({
  type: z.literal("delete_document"), document_id: processReceipt.shape.document_id.nullable(),
}).refine(job => job.document_id !== null || job.status === "succeeded");

export function verifyDeleteReceipt(data: unknown, target: Target) {
  const parsed = deleteReceipt.safeParse(data);
  if (!parsed.success || parsed.data.source_id !== target.sourceId
    || (parsed.data.document_id !== null && parsed.data.document_id !== target.documentId))
    throw badResponse();
  return parsed.data;
}

const badResponse = () => new CliError("INVALID_RESPONSE", "Unexpected deletion target or cleanup job", {
  exitCode: exitCodes.internalError,
});
const blocked = (message: string) => new CliError("DOCUMENT_NOT_READY", message, {
  exitCode: exitCodes.documentNotReady,
});

type DeleteClient = Pick<SagClient, "listDocuments" | "getSource" | "getDocument">;

async function listedTarget(client: DeleteClient, target: Target, signal?: AbortSignal) {
  const rows = await client.listDocuments(target.sourceId, { signal });
  if (rows.some(row => row.source_id !== target.sourceId)) throw badResponse();
  const matches = rows.filter(row => row.id === target.documentId);
  if (matches.length > 1) throw badResponse();
  return matches[0];
}

function displayName(name: string) {
  // Avoid terminal escapes, line breaks or bidi controls in the approval prompt.
  if (!name.trim() || /[\p{Cc}\p{Zl}\p{Zp}\p{Bidi_Control}]/u.test(name)) throw badResponse();
  return JSON.stringify(name);
}

// The UI decision belongs to this exact source and file. Do not persist names
// or approval state. A replay uses the original receipt without a new write.
export async function approveDocumentDelete(
  client: DeleteClient, target: Target, approve: DeleteApproval, signal?: AbortSignal,
) {
  const { sourceId, documentId } = target;
  try {
    const source = await client.getSource(sourceId, { signal });
    if (source.id !== sourceId) throw badResponse();
    if (source.status === "deleting" || source.status === "delete_failed")
      throw blocked("Source cleanup is pending or failed");
    const row = await listedTarget(client, target, signal);
    if (!row) throw new CliError("RESOURCE_NOT_FOUND", "The document is not in the selected source", {
      exitCode: exitCodes.resourceNotFound,
    });
    if (row.status === "deleting" || row.status === "delete_failed" || row.deletion_job != null)
      throw blocked("Document cleanup already requested. Check the source list and existing job.");
    const prompt = "Permanently delete one document " + displayName(row.filename) + " (ID " + documentId
      + ") from source " + displayName(source.name) + " (ID " + sourceId + ")? "
      + "This can stop its processing and removes its file and derived knowledge from the current source version. "
      + "The source and other documents remain. This cannot be undone. Saved snapshots may retain copies.";
    if (await approve(prompt) !== true) throw new DeleteDeclined();
    // An interactive prompt can be left open while the document changes.
    const current = await client.getDocument(sourceId, documentId, { signal });
    if (current.source_id !== sourceId || current.id !== documentId || current.filename !== row.filename
      || current.created_at !== row.created_at || current.status === "deleting"
      || current.status === "delete_failed" || current.deletion_job != null) throw badResponse();
    return { filename: row.filename, sourceName: source.name };
  } catch (error) {
    if (error instanceof DeleteDeclined) throw error;
    const mapped = toPersonalCliError(error);
    throw new CliError(mapped.code, error instanceof CliError ? error.message : "Cannot verify the deletion target.", {
      exitCode: mapped.exitCode, status: mapped.metadata.status,
      details: { stage: "document_check", sourceId, documentId, submitted: false },
      hint: "No deletion submitted. Check the source and document with aimkb document list --source " + sourceId,
    });
  }
}

// Only read APIs are reachable after the DELETE has returned a receipt.
export async function reviewDeletion(
  options: SagClientOptions, target: Target, receipt: Record<string, unknown>, flags: PersonalJobWaitOptions & { wait?: boolean },
) {
  const started = Date.now();
  const budget = flags.wait ? waitSettings(options, flags).timeoutMs : undefined;
  let result = receipt;
  let status = receipt.status;
  let stage = "job_wait";
  let listedStatus: string | null | undefined;
  let deadline: AbortSignal | undefined;
  try {
    if (flags.wait) {
      try {
        result = await waitForSubmission(options, receipt, flags, { ...target, deletion: true });
        status = (result.job as { status: string }).status;
      } catch (error) {
        const failure = toPersonalCliError(error);
        if (failure.code !== "PROCESSING_FAILED") throw failure;
        status = "failed";
        result = { ...receipt, job: failure.metadata.details?.job, jobFinished: true };
      }
    }
    if (status !== "succeeded" && status !== "failed")
      return { ...result, cleanupStatus: status ?? "unknown", deletionVerified: null };

    stage = "document_list";
    const remaining = budget === undefined ? undefined : budget - (Date.now() - started);
    if (remaining !== undefined && remaining <= 0)
      throw new CliError("REQUEST_TIMEOUT", "Cleanup check timed out", { exitCode: exitCodes.networkUnreachable });
    deadline = remaining === undefined ? undefined : AbortSignal.timeout(remaining);
    const signal = deadline && flags.signal ? AbortSignal.any([flags.signal, deadline]) : deadline ?? flags.signal;
    const row = await listedTarget(new SagClient(options), target, signal);
    signal?.throwIfAborted();
    listedStatus = row?.status ?? null;
    if (status === "failed" || row?.status === "delete_failed")
      throw new CliError("PROCESSING_FAILED", "Document cleanup failed", { exitCode: exitCodes.documentNotReady });
    if (row) throw blocked("Cleanup job succeeded but the document is still listed");
    return {
      ...result, jobFinished: true, cleanupStatus: status, deletionVerified: true,
      documentListed: false, hint: "Cleanup succeeded and the target is absent from the source list.",
    };
  } catch (error) {
    const failure = flags.signal?.aborted && stage === "document_list"
      ? new CliError("REQUEST_CANCELLED", "Cleanup check cancelled", { exitCode: exitCodes.interrupted })
      : deadline?.aborted
        ? new CliError("REQUEST_TIMEOUT", "Cleanup check timed out", { exitCode: exitCodes.networkUnreachable })
        : toPersonalCliError(error);
    const tracking = stage === "job_wait" ? failure.metadata.details : undefined;
    const failed = status === "failed" || listedStatus === "delete_failed";
    throw new CliError(failure.code, failed ? "Document cleanup failed."
      : "Deletion accepted. Cleanup could not be verified (" + failure.code + ").", {
      exitCode: failure.exitCode, status: failure.metadata.status,
      hint: "Do not resubmit. Check the original job and source list.\n" + (receipt.checks as string[]).join("\n"),
      details: {
        ...result, ...tracking, stage, accepted: true, outcome: "confirmed",
        jobFinished: stage === "document_list" ? true : tracking?.jobFinished ?? null,
        cleanupStatus: failed ? "failed" : "unknown", deletionVerified: listedStatus === undefined ? null : false,
        ...(listedStatus === undefined ? {} : { documentListed: listedStatus !== null, documentStatus: listedStatus }),
      },
    });
  }
}
