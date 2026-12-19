"use client";

import { CheckCircle2, ChevronRight, Circle, Loader2, Pause, XCircle } from "lucide-react";
import { useFormatter, useTranslations } from "next-intl";

import type { DocumentActivity } from "@/lib/document-activity";
import {
  documentProcessingState,
  type DocumentSubtaskStatus,
} from "@/lib/document-processing";
import type { Doc } from "@/lib/types";
import { cn } from "@/lib/utils";
import { DeleteStageList } from "./delete-stage-list";
import { DocumentActivityBadge } from "./status-badge";

type Props = { document: Doc; activity?: DocumentActivity };

export function DocumentProcessingBadge({ document, activity }: Props) {
  const t = useTranslations("DocumentProcessing");
  const state = documentProcessingState(document, activity);
  if (state.subtasks?.some((task) => task.status === "active")) return null;
  return <DocumentActivityBadge phase={state.phase} label={state.stage ? t(state.stage) : undefined} />;
}

function SubtaskIcon({ status }: { status: DocumentSubtaskStatus }) {
  if (status === "done") return <CheckCircle2 className="size-3 shrink-0 text-emerald-600 dark:text-emerald-400" />;
  if (status === "active") return <Loader2 className="size-3 shrink-0 animate-spin text-primary" />;
  if (status === "paused") return <Pause className="size-3 shrink-0 text-amber-600 dark:text-amber-400" />;
  if (status === "failed") return <XCircle className="size-3 shrink-0 text-destructive" />;
  return <Circle className="size-3 shrink-0 text-muted-foreground/45" />;
}

export function DocumentProcessingProgress({ document, activity, detail = false, compact = false }: Props & {
  detail?: boolean;
  compact?: boolean;
}) {
  const t = useTranslations("DocumentProcessing");
  const format = useFormatter();
  const { stage, counts, fraction, images, showBar, subtasks, phase } = documentProcessingState(document, activity);
  if (phase === "deleting") {
    // The detail panel does not derive a mutation activity object; fall back to
    // the deletion job carried on the document so the checklist follows it.
    return (
      <DeleteStageList
        stage={activity?.deleteStage ?? document.deletion_job?.stage}
        namespace="DocumentProcessing"
        compact={compact}
        className="mt-1.5"
      />
    );
  }
  const showFinalizingDetail = detail && stage === "finalizing";
  if (!subtasks && !counts && !showFinalizingDetail) return null;

  const countLabel = counts ? t(images ? "images" : "chunks", counts) : null;
  // Do not round an incomplete subtask up to 100% on large documents.
  const percent = fraction === null ? null : format.number(Math.min(fraction, 0.999), {
    style: "percent", maximumFractionDigits: 1,
  });
  const imageDetail = images && [
    document.has_publication && t(phase === "paused" ? "imagesPaused" : "imagesIncomplete"),
    stage === "image_indexing" && document.total_images == null && t("scanningImages"),
    stage === "image_indexing" && document.total_images === 0 && !document.failed_images && t("noImages"),
    stage === "image_indexing" && counts && counts.completed === counts.total && t("verifyingImages"),
  ].filter(Boolean).join(" · ");
  const progressLabel = [
    countLabel,
    images && counts && document.reused_images != null && t("reusedImages", { count: document.reused_images }),
    images && document.failed_images != null && (counts || document.failed_images > 0)
      && t("failedImages", { count: document.failed_images }),
  ].filter(Boolean).join(" · ");
  const barWidthClass = compact ? "w-full" : "w-full max-w-xs";

  return (
    <div className={cn("mt-1.5 space-y-1.5 text-muted-foreground", compact ? "text-[11px]" : "text-xs")}>
      {subtasks && (
        <ol
          role="list"
          aria-label={t("subtasksTitle")}
          className="flex flex-wrap items-center gap-x-1.5 gap-y-1"
        >
          {subtasks.map((task, index) => (
            <li
              key={task.id}
              role="listitem"
              aria-current={task.status === "active" ? "step" : undefined}
              data-subtask={task.id}
              data-subtask-status={task.status}
              className="inline-flex items-center gap-1"
            >
              {index > 0 && <ChevronRight className="size-3 shrink-0 text-muted-foreground/40" aria-hidden="true" />}
              <span aria-hidden="true" className="inline-flex">
                <SubtaskIcon status={task.status} />
              </span>
              <span
                className={cn(
                  task.status === "active" && "font-medium text-foreground",
                  task.status === "done" && "text-foreground/75",
                  task.status === "failed" && "text-destructive",
                  task.status === "pending" && "text-muted-foreground/65",
                )}
              >
                {t(`subtasks.${task.id}`)}
                {percent && task.id === (images ? "imageEmbed" : "extract") && (
                  <span className="whitespace-nowrap tabular-nums"> {percent}</span>
                )}
              </span>
              <span className="sr-only">{t(`subtaskStatus.${task.status}`)}</span>
            </li>
          ))}
        </ol>
      )}
      {showFinalizingDetail && (
        <p className="text-xs text-muted-foreground" role="status">{t("finalizingDescription")}</p>
      )}
      {imageDetail && <p role="status">{imageDetail}</p>}
      {progressLabel && <span className="block tabular-nums">{progressLabel}</span>}
      {showBar && counts && (
        <div
          role="progressbar"
          aria-label={t(images ? "imageProgress" : "chunkProgress")}
          aria-valuemin={0}
          aria-valuemax={counts.total}
          aria-valuenow={counts.completed}
          aria-valuetext={`${percent} · ${progressLabel}`}
          className={cn("h-1.5 overflow-hidden rounded-full bg-muted", barWidthClass)}
        >
          <div
            className="h-full rounded-full bg-primary/70 transition-[width] duration-300"
            style={{ width: `${100 * counts.completed / counts.total}%` }}
          />
        </div>
      )}
    </div>
  );
}
