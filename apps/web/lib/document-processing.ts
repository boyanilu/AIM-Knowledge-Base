import type { DocumentActivity, DocumentActivityPhase } from "./document-activity";
import type { Doc } from "./types";

const STAGES = [
  "queued", "parsing", "chunking", "indexing", "waiting_extraction",
  "extracting", "finalizing", "image_indexing", "waiting_retry",
] as const;

export type DocumentProcessingStage = typeof STAGES[number];
export type DocumentSubtaskId = "parse" | "chunkEmbed" | "extract" | "entityEmbed" | "imageEmbed";
export type DocumentSubtaskStatus = "pending" | "waiting" | "active" | "done" | "paused" | "failed";

export interface DocumentSubtask {
  id: DocumentSubtaskId;
  status: DocumentSubtaskStatus;
}

const SUBTASK_ORDER: readonly DocumentSubtaskId[] = ["parse", "chunkEmbed", "extract", "entityEmbed", "imageEmbed"];

// Chunking groups with indexing (splitting and embedding chunks are one
// user-visible subtask), not with parsing; finalizing is where extracted
// entities/events are persisted, so it is its own "entity embedding" subtask.
function stageSubtaskIndex(stage: DocumentProcessingStage): number {
  switch (stage) {
    case "queued":
    case "parsing":
    case "waiting_retry":
      return 0;
    case "chunking":
    case "indexing":
      return 1;
    case "waiting_extraction":
    case "extracting":
      return 2;
    case "finalizing":
      return 3;
    case "image_indexing":
      return 4;
    default: {
      const unreachable: never = stage;
      return unreachable;
    }
  }
}

function buildSubtasks(
  phase: DocumentActivityPhase,
  stage: DocumentProcessingStage | null,
  rawStage: DocumentProcessingStage | null,
): DocumentSubtask[] | null {
  if (stage !== null) {
    if (stage === "queued" || stage === "waiting_retry") {
      return SUBTASK_ORDER.map((id) => ({ id, status: "pending" }));
    }
    const currentIndex = stageSubtaskIndex(stage);
    return SUBTASK_ORDER.map((id, index) => ({
      id,
      status: index < currentIndex ? "done" : index === currentIndex ? "active" : "pending",
    }));
  }
  // The original job retains the published text while image work is queued or stopping.
  if (rawStage === "image_indexing" && (
    phase === "pending" || phase === "waiting-retry" || phase === "requeueing"
    || phase === "resuming" || phase === "pausing"
  )) {
    return SUBTASK_ORDER.map((id) => ({ id, status: id === "imageEmbed" ? "waiting" : "done" }));
  }
  if ((phase === "paused" || phase === "failed") && rawStage !== null) {
    // A failure before the parser binds says nothing about parsing: the document
    // never entered that subtask, so the status badge carries the failure instead.
    if (rawStage === "queued" || rawStage === "waiting_retry") return null;
    const stopIndex = stageSubtaskIndex(rawStage);
    return SUBTASK_ORDER.map((id, index) => ({
      id,
      status: index < stopIndex ? "done" : index === stopIndex ? phase : "pending",
    }));
  }
  return null;
}

function progressCounts(completed?: number | null, total?: number | null) {
  if (typeof completed !== "number" || !Number.isSafeInteger(completed) || completed < 0
    || typeof total !== "number" || !Number.isSafeInteger(total) || total <= 0 || completed > total) {
    return null;
  }
  return { completed, total };
}

function imageBreakdown(document: Doc, counts: ReturnType<typeof progressCounts>) {
  const { failed_images: failed, reused_images: reused } = document;
  // A failed request may not identify any bad images. Only explicit per-image
  // failures reduce the remaining work. Reused images are already verified.
  const unverified = counts ? counts.total - counts.completed : null;
  const failures = failed != null && Number.isSafeInteger(failed) && failed >= 0
    && (unverified === null || failed <= unverified) ? failed : null;
  return {
    reused: counts && reused != null && Number.isSafeInteger(reused) && reused > 0 && reused <= counts.completed
      ? reused : null,
    failed: failures,
    remaining: unverified !== null && failures !== null ? unverified - failures : null,
  };
}

/** Control and terminal states always win over the last recorded processing stage. */
export function documentProcessingState(document: Doc, activity?: DocumentActivity) {
  const phase = activity?.phase ?? document.status;
  const active = phase === document.status
    && (phase === "pending" || phase === "loading" || phase === "extracting");
  const rawStage = STAGES.includes(document.processing_stage as DocumentProcessingStage)
    ? document.processing_stage as DocumentProcessingStage
    : null;
  let stage = active && !(phase === "pending" && rawStage === "image_indexing") ? rawStage : null;
  const chunks = progressCounts(document.processed_chunks, document.total_chunks);

  // The last chunk callback can precede the finalizing snapshot; it is not readiness.
  if (stage === "extracting" && chunks && chunks.completed === chunks.total) stage = "finalizing";
  const subtasks = buildSubtasks(phase, stage, rawStage);
  const images = rawStage === "image_indexing" && subtasks !== null;
  const retainChunks = (phase === "paused" || phase === "failed")
    && (rawStage === "extracting" || rawStage === "finalizing");
  const counts = images
    ? progressCounts(document.processed_images, document.total_images)
    : stage === "extracting" || retainChunks ? chunks : null;
  // Final verification and publication can still fail when all per-item counts match.
  const fraction = counts && counts.completed < counts.total ? counts.completed / counts.total : null;
  const showBar = (stage === "extracting" || stage === "image_indexing") && fraction !== null;
  const imageCounts = images ? imageBreakdown(document, counts) : null;
  return { phase, stage, counts, fraction, images, imageCounts, showBar, subtasks };
}
