"use client";

import { CheckCircle2, ChevronRight, Circle, Loader2, Pause, XCircle } from "lucide-react";
import { useTranslations } from "next-intl";

import type { DocumentActivity } from "@/lib/document-activity";
import {
  documentProcessingState,
  type DocumentSubtaskStatus,
} from "@/lib/document-processing";
import type { Doc } from "@/lib/types";
import { cn } from "@/lib/utils";
import { DocumentActivityBadge } from "./status-badge";

type Props = { document: Doc; activity?: DocumentActivity };

export function DocumentProcessingBadge({ document, activity }: Props) {
  const t = useTranslations("DocumentProcessing");
  const state = documentProcessingState(document, activity);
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
  const { stage, counts, showBar, showIndeterminateBar, subtasks } = documentProcessingState(document, activity);
  const showFinalizingDetail = detail && stage === "finalizing";
  if (!subtasks && !counts && !showFinalizingDetail) return null;

  const chunkLabel = counts ? t("chunks", counts) : null;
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
              </span>
              <span className="sr-only">{t(`subtaskStatus.${task.status}`)}</span>
            </li>
          ))}
        </ol>
      )}
      {showFinalizingDetail && (
        <p className="text-xs text-muted-foreground" role="status">{t("finalizingDescription")}</p>
      )}
      {chunkLabel && <span className="block tabular-nums">{chunkLabel}</span>}
      {showBar && counts && chunkLabel && (
        <div
          role="progressbar"
          aria-label={t("chunkProgress")}
          aria-valuemin={0}
          aria-valuemax={counts.total}
          aria-valuenow={counts.completed}
          aria-valuetext={chunkLabel}
          className={cn("h-1.5 overflow-hidden rounded-full bg-muted", barWidthClass)}
        >
          <div
            className="h-full rounded-full bg-primary/70 transition-[width] duration-300"
            style={{ width: `${100 * counts.completed / counts.total}%` }}
          />
        </div>
      )}
      {/* Labeled with the active stage so this bar reads as that one subtask's
          progress, never as an ambiguous overall indicator. */}
      {showIndeterminateBar && stage && (
        <div className="space-y-1">
          {!showFinalizingDetail && <span className="block font-medium text-foreground">{t(stage)}</span>}
          <div
            role="progressbar"
            data-progress-indeterminate="true"
            aria-label={t(stage)}
            className={cn("h-1.5 overflow-hidden rounded-full bg-muted", barWidthClass)}
          >
            <div className="h-full w-2/5 rounded-full bg-primary/45 motion-safe:animate-pulse" />
          </div>
        </div>
      )}
    </div>
  );
}
