"use client";

import { useTranslations } from "next-intl";

import type { DocumentActivity } from "@/lib/document-activity";
import { documentProcessingState } from "@/lib/document-processing";
import type { Doc } from "@/lib/types";
import { cn } from "@/lib/utils";
import { DocumentActivityBadge } from "./status-badge";

type Props = { document: Doc; activity?: DocumentActivity };

export function DocumentProcessingBadge({ document, activity }: Props) {
  const t = useTranslations("DocumentProcessing");
  const state = documentProcessingState(document, activity);
  return <DocumentActivityBadge phase={state.phase} label={state.stage ? t(state.stage) : undefined} />;
}

type DeleteStage = "preparing" | "engine_data" | "image_vectors" | "files" | "completed";
const DELETE_STAGES = new Set<string>(["preparing", "engine_data", "image_vectors", "files", "completed"]);

function isDeleteStage(value: string | null | undefined): value is DeleteStage {
  return typeof value === "string" && DELETE_STAGES.has(value);
}

export function DocumentProcessingProgress({ document, activity, detail = false, compact = false }: Props & {
  detail?: boolean;
  compact?: boolean;
}) {
  const t = useTranslations("DocumentProcessing");
  const { stage, counts, showBar, phase } = documentProcessingState(document, activity);
  if (phase === "deleting") {
    // The detail panel does not derive a mutation activity object; fall back to
    // the deletion job carried on the document so its bar shows live progress.
    const deleteJob = document.deletion_job;
    const rawProgress = activity?.progress ?? (deleteJob ? deleteJob.progress * 100 : 0);
    const percent = Math.min(100, Math.max(0, Math.round(rawProgress)));
    const deleteStageValue = activity?.deleteStage ?? deleteJob?.stage;
    const deleteStage = isDeleteStage(deleteStageValue)
      ? t(`deleteStages.${deleteStageValue}`)
      : t("deleteStages.default");
    const label = `${deleteStage} · ${percent}%`;
    return (
      <div className={cn("mt-1.5 space-y-1 text-muted-foreground", compact ? "text-[11px]" : "text-xs")}>
        <span className="block tabular-nums">{label}</span>
        <div
          role="progressbar"
          aria-label={t("deleteProgress")}
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={percent}
          aria-valuetext={label}
          className={cn("h-1.5 w-full overflow-hidden rounded-full bg-muted", !compact && "max-w-56")}
        >
          <div
            className="h-full rounded-full bg-destructive/70 transition-[width] duration-300"
            style={{ width: `${Math.max(percent, 4)}%` }}
          />
        </div>
      </div>
    );
  }
  if (detail && stage === "finalizing") {
    return <p className="text-xs text-muted-foreground" role="status">{t("finalizingDescription")}</p>;
  }
  if (!counts) return null;
  const label = t("chunks", counts);
  return (
    <div className={cn("mt-1 space-y-1.5 text-muted-foreground", compact ? "text-[11px]" : "text-xs")}>
      <span className="tabular-nums">{label}</span>
      {showBar && (
        <div
          role="progressbar"
          aria-label={t("chunkProgress")}
          aria-valuemin={0}
          aria-valuemax={counts.total}
          aria-valuenow={counts.completed}
          aria-valuetext={label}
          className={cn("h-1 w-full overflow-hidden rounded-full bg-muted", !compact && "max-w-56")}
        >
          <div className="h-full rounded-full bg-primary/60 transition-[width] duration-300"
            style={{ width: `${100 * counts.completed / counts.total}%` }} />
        </div>
      )}
    </div>
  );
}
