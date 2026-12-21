import { SagClient, type SagClientOptions } from "@zleap-ai/sag-sdk/personal";
import { z } from "zod";
import { CliError, exitCodes } from "../../../shared/cli/errors.js";
import { toPersonalCliError } from "./client.js";

export const restartCode = "document_restart_required";
export const restartHint = "Review the document in the AIM-KB UI and confirm the restart there. Do not resubmit automatically.";
const imageCount = z.number().int().nonnegative().nullish().catch(undefined);
export const imageProgress = z.object({
  processed_images: imageCount, total_images: imageCount, reused_images: imageCount, failed_images: imageCount,
});
const processState = z.enum(["queued", "running", "paused", "succeeded", "failed"]);
const id = z.string().regex(/^[A-Za-z0-9_][A-Za-z0-9_-]*$/u);
export const processReceipt = z.object({
  id, source_id: id, document_id: id, type: z.literal("process_document"), status: processState,
  progress: z.number().optional(), attempts: z.number().int().nonnegative().optional(),
});

type Target = { sourceId: string; documentId: string };
export function verifyProcessJob(data: unknown, target: Target) {
  const result = processReceipt.safeParse(data);
  if (!result.success || result.data.source_id !== target.sourceId || result.data.document_id !== target.documentId)
    throw new CliError("INVALID_RESPONSE", "Unexpected process_document receipt", { exitCode: exitCodes.internalError });
  return result.data;
}

export function restartInfo(inputUnavailable = false) {
  return {
    problemCode: restartCode, accepted: false, restartRequired: true,
    stage: inputUnavailable ? "resume_input_unavailable" : "restart_confirmation",
    hint: inputUnavailable
      ? "Restore the original file and its referenced resources. Review the document in the AIM-KB UI before retrying."
      : restartHint,
  };
}

export function restartRequired(details: Record<string, unknown>, status?: number) {
  const missing = details.stage === "resume_input_unavailable";
  const { hint, ...info } = restartInfo(missing);
  const message = missing ? "Document input is unavailable." : "Document restart requires confirmation in the AIM-KB UI.";
  return new CliError("DOCUMENT_NOT_READY", message, {
    exitCode: exitCodes.documentNotReady, status, problemCode: restartCode, hint,
    details: { ...details, ...info },
  });
}

// Read only the specified document. The SDK also passes through arbitrary fields,
// so project a small set of typed status fields and never include worker messages.
export async function readProcessDocument(client: SagClient, target: Target, signal?: AbortSignal) {
  const doc = await client.getDocument(target.sourceId, target.documentId, { signal });
  if (doc.id !== target.documentId || doc.source_id !== target.sourceId)
    throw new CliError("INVALID_RESPONSE", "Document does not match the requested target", {
      exitCode: exitCodes.internalError,
    });
  const stage = (value: unknown) => typeof value === "string" && /^[a-z][a-z_]{0,30}$/u.test(value)
    ? value : undefined;
  return {
    id: doc.id, source_id: doc.source_id, status: doc.status, progress: doc.progress,
    has_publication: typeof doc.has_publication === "boolean" ? doc.has_publication : null,
    processing_stage: stage(doc.processing_stage), error_stage: stage(doc.error_stage), error_layer: stage(doc.error_layer),
    ...imageProgress.parse(doc),
  };
}

export async function checkReprocess(options: SagClientOptions, target: Target, signal?: AbortSignal) {
  const details = { sourceId: target.sourceId, documentId: target.documentId, stage: "document_check", submitted: false };
  const document = await readProcessDocument(new SagClient(options), target, signal).catch(error => {
    const mapped = toPersonalCliError(error);
    throw new CliError(mapped.code, "Cannot verify the document. Reprocessing was not submitted.", {
      exitCode: mapped.exitCode, status: mapped.metadata.status, details,
    });
  });
  // A previous request may have put the document on hold. Never clear the hold
  // or send a second POST to obtain another confirmation.
  if (document.processing_stage === "waiting_confirmation") throw restartRequired({ ...details, document });
  if (document.status === "deleting" || document.status === "delete_failed")
    throw new CliError("DOCUMENT_NOT_READY", "Cannot reprocess a document marked for deletion.", {
      exitCode: exitCodes.documentNotReady, details: { ...details, document },
    });
  // Bind a failed-document retry to its recovery path. A bare POST could
  // start a fresh parse if another worker finishes between the GET and POST.
  if (document.status === "failed") return document.processing_stage === "image_indexing"
    ? { retry_images_only: true } : { retry_from_checkpoint: true };
}

// SDK HTTP messages and problem codes may echo a submitted or newly issued
// confirmation. Only the documented challenge code may pass through.
export function reprocessFailure(error: CliError) {
  const { status, problemCode, details } = error.metadata;
  if (status === 409 && problemCode === restartCode && !details?.accepted)
    return restartRequired({ outcome: "failed" }, status);
  if (status === undefined) return error;
  const message = details?.accepted ? "Reprocessing accepted. Could not verify task status."
    : status === 409 ? "Reprocessing conflict. Check the document and any restart confirmation in the AIM-KB UI."
    : "Could not verify the reprocessing response (HTTP " + status + ").";
  return new CliError(error.code, message, {
    exitCode: error.exitCode, status, details, hint: error.hint,
  });
}
