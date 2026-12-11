import type { DocumentActivity } from "./document-activity";
import type { Doc } from "./types";

const STAGES = [
  "queued", "parsing", "chunking", "indexing", "waiting_extraction",
  "extracting", "finalizing", "waiting_retry",
] as const;

export type DocumentProcessingStage = typeof STAGES[number];
export type DocumentSubtaskId = "parse" | "chunkEmbed" | "extract" | "entityEmbed";
export type DocumentSubtaskStatus = "pending" | "active" | "done" | "paused" | "failed";

export interface DocumentSubtask {
  id: DocumentSubtaskId;
  status: DocumentSubtaskStatus;
}

const SUBTASK_ORDER: readonly DocumentSubtaskId[] = ["parse", "chunkEmbed", "extract", "entityEmbed"];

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
    default: {
      const unreachable: never = stage;
      return unreachable;
    }
  }
}

function buildSubtasks(
  active: boolean,
  phase: string,
  stage: DocumentProcessingStage | null,
  rawStage: DocumentProcessingStage | null,
): DocumentSubtask[] | null {
  if (active && stage !== null) {
    if (stage === "queued" || stage === "waiting_retry") {
      return SUBTASK_ORDER.map((id) => ({ id, status: "pending" }));
    }
    const currentIndex = stageSubtaskIndex(stage);
    return SUBTASK_ORDER.map((id, index) => ({
      id,
      status: index < currentIndex ? "done" : index === currentIndex ? "active" : "pending",
    }));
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

/** Control and terminal states always win over the last recorded processing stage. */
export function documentProcessingState(document: Doc, activity?: DocumentActivity) {
  const phase = activity?.phase ?? document.status;
  const active = phase === document.status
    && (phase === "pending" || phase === "loading" || phase === "extracting");
  const rawStage = STAGES.includes(document.processing_stage as DocumentProcessingStage)
    ? document.processing_stage as DocumentProcessingStage
    : null;
  let stage = active ? rawStage : null;
  const completed = document.processed_chunks;
  const total = document.total_chunks;
  const validCounts = typeof completed === "number" && Number.isSafeInteger(completed) && completed >= 0
    && typeof total === "number" && Number.isSafeInteger(total) && total > 0 && completed <= total;

  // The last chunk callback can precede the finalizing snapshot; it is not readiness.
  if (stage === "extracting" && validCounts && completed === total) stage = "finalizing";
  const retainCounts = (phase === "paused" || phase === "failed")
    && (document.processing_stage === "extracting" || document.processing_stage === "finalizing");
  const counts = validCounts && (stage === "extracting" || retainCounts) ? { completed, total } : null;
  const showBar = stage === "extracting" && counts !== null;
  const showIndeterminateBar = active
    && stage !== null
    && !showBar
    && stage !== "queued"
    && stage !== "waiting_retry";
  const subtasks = buildSubtasks(active, phase, stage, rawStage);
  return { phase, stage, counts, showBar, showIndeterminateBar, subtasks };
}
