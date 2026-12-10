"use client";

import * as React from "react";
import { useTranslations } from "next-intl";
import { toast } from "sonner";

import { api, ApiError } from "@/lib/api";
import type { BackgroundJob, Source } from "@/lib/types";
import { isSourceDeleting } from "@/lib/source-activity";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";

type DeleteStage = "preparing" | "engine_data" | "image_vectors" | "files" | "completed";
const DELETE_STAGES = new Set<string>(["preparing", "engine_data", "image_vectors", "files", "completed"]);

function isDeleteStage(value: string | null | undefined): value is DeleteStage {
  return typeof value === "string" && DELETE_STAGES.has(value);
}

function clampPercent(progress: number | undefined): number {
  return Math.min(100, Math.max(0, Math.round((progress ?? 0) * 100)));
}

export function useSourceDeletion(source: Source, onChanged?: () => void) {
  const t = useTranslations("SourceCard");
  const [job, setJob] = React.useState<BackgroundJob | null>(source.deletion_job ?? null);
  const [busy, setBusy] = React.useState(false);
  const completed = React.useRef<string | null>(null);

  React.useEffect(() => {
    setJob((current) => {
      const incoming = source.deletion_job ?? null;
      if (!incoming) return current && current.source_id === source.id ? current : null;
      if (
        current
        && current.id === incoming.id
        && current.status === incoming.status
        && current.progress > incoming.progress
      ) {
        return current;
      }
      return incoming;
    });
  }, [source.id, source.deletion_job]);

  React.useEffect(() => {
    if (!job) return;
    if (job.status === "succeeded") {
      if (completed.current !== job.id) {
        completed.current = job.id;
        toast.success(t("deleted"));
        onChanged?.();
      }
      return;
    }
    if (job.status !== "queued" && job.status !== "running") return;
    let cancelled = false;
    const timer = window.setTimeout(async () => {
      try {
        const next = await api.getJob(job.id);
        if (!cancelled) {
          setJob(next);
          if (next.status !== job.status) onChanged?.();
        }
      } catch (error) {
        if (!cancelled) {
          toast.error(error instanceof ApiError ? error.message : t("deleteFailed"));
          onChanged?.();
        }
      }
    }, 1000);
    return () => { cancelled = true; window.clearTimeout(timer); };
  }, [job, onChanged, t]);

  async function submit() {
    if (busy) return false;
    setBusy(true);
    try {
      setJob(await api.deleteSource(source.id));
      toast.message(t("deleteSubmitted"));
      onChanged?.();
      return true;
    } catch (error) {
      toast.error(error instanceof ApiError ? error.message : t("deleteFailed"));
      return false;
    } finally {
      setBusy(false);
    }
  }

  const active = isSourceDeleting(source) || job !== null;
  const paused = job?.status === "paused";
  const failed = job ? job.status === "failed" : source.status === "delete_failed";
  const progress = clampPercent(job?.progress);
  const stage: DeleteStage | null = isDeleteStage(job?.stage) ? job.stage : null;
  const running = active && !paused && !failed && job?.status !== "succeeded";
  return {
    active,
    busy,
    submit,
    job,
    progress,
    stage,
    running,
    canContinue: paused || failed || (active && !job),
    label: job?.status === "succeeded" ? t("deleted")
      : paused ? t("deletePaused") : failed ? t("deleteFailed") : t("deleting"),
  };
}

export function SourceDeletionStatus({ deletion }: { deletion: ReturnType<typeof useSourceDeletion> }) {
  const t = useTranslations("SourceCard");
  if (!deletion.active) return null;
  const stageLabel = deletion.stage ? t(`deleteStages.${deletion.stage}`) : null;
  const progressText = stageLabel
    ? `${deletion.label} ${stageLabel} (${deletion.progress}%)`
    : `${deletion.label} (${deletion.progress}%)`;
  return (
    <div role="status" className="pointer-events-auto relative z-20 flex w-full max-w-xs flex-col gap-1.5 text-xs text-muted-foreground">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span title={deletion.job?.error ?? undefined}>
          {deletion.running && stageLabel ? `${deletion.label} ${stageLabel}` : deletion.label}
        </span>
        {deletion.running && (
          <span className="font-mono text-[11px] tabular-nums">{deletion.progress}%</span>
        )}
        {deletion.canContinue && (
          <Button variant="outline" size="sm" disabled={deletion.busy} onClick={() => void deletion.submit()}>
            {deletion.busy && <Spinner />}{t("continueDelete")}
          </Button>
        )}
      </div>
      {deletion.running && (
        <div
          role="progressbar"
          aria-label={t("deleteProgress")}
          aria-valuemin={0}
          aria-valuemax={100}
          aria-valuenow={deletion.progress}
          aria-valuetext={progressText}
          className="h-1.5 w-full overflow-hidden rounded-full bg-muted"
        >
          <div
            className="h-full rounded-full bg-destructive/70 transition-[width] duration-300"
            style={{ width: `${Math.max(deletion.progress, 4)}%` }}
          />
        </div>
      )}
    </div>
  );
}
