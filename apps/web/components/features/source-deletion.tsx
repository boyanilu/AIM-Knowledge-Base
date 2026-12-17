"use client";

import * as React from "react";
import * as Popover from "@radix-ui/react-popover";
import { Check, ChevronDown, Loader2, Play } from "lucide-react";
import { useNow, useTranslations } from "next-intl";
import { toast } from "sonner";

import { api, ApiError } from "@/lib/api";
import type { BackgroundJob, Source, SourceDeletionProgress, VectorTableProgress } from "@/lib/types";
import { isSourceDeleting } from "@/lib/source-activity";
import { cn } from "@/lib/utils";
import { Badge, badgeVariants } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { isDeleteStage } from "./delete-stage-list";

function tableSummary(tables: VectorTableProgress[]) {
  const deleted = tables.filter((table) => table.status === "deleted");
  if (!deleted.length || deleted.some((table) => table.deleted_rows == null || table.elapsed_ms == null)) {
    return null;
  }
  return {
    count: deleted.reduce((total, table) => total + (table.deleted_rows ?? 0), 0),
    ms: deleted.reduce((total, table) => total + (table.elapsed_ms ?? 0), 0),
  };
}

function confirmedTables(progress?: SourceDeletionProgress | null) {
  return progress?.partitions.reduce(
    (total, part) => total + part.tables.filter((table) => table.status !== "pending").length, 0,
  ) ?? 0;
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
        && current.attempts === incoming.attempts
        && (current.progress > incoming.progress || (
          current.progress === incoming.progress
          && confirmedTables(current.deletion_progress) > confirmedTables(incoming.deletion_progress)
        ))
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
        const summary = tableSummary(job.deletion_progress?.partitions.flatMap((part) => part.tables) ?? []);
        toast.success(t("deleted"), summary ? { description: t("deleteDetails.summary", summary) } : undefined);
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
  const stage = isDeleteStage(job?.stage) ? job.stage : null;
  const progress = job?.deletion_progress;
  const partition = progress?.partitions[progress.partition - 1];
  const tables = partition?.tables ?? [];
  const done = tables.filter((table) => table.status !== "pending").length;
  const hasDetails = tables.length > 0 || (progress?.partitions.length ?? 0) > 1;
  function statusLabel() {
    if (job?.status === "succeeded") return t("deleted");
    if (paused) return hasDetails ? t("deleteDetails.paused") : t("deletePaused");
    if (failed) return hasDetails ? t("deleteDetails.failed") : t("deleteFailed");
    if (job?.status !== "running" || !hasDetails) return t("deleting");
    if (stage === "files" || stage === "image_vectors") return t(`deleteDetails.${stage}`);
    if (stage !== "engine_data" || !tables.length) return t("deleting");
    if (partition?.completed) return t("deleteDetails.finishing");
    if (done === tables.length) return t("deleteDetails.graph");
    return t("deleteDetails.vectors", { done, total: tables.length });
  }
  return {
    active,
    busy,
    submit,
    failed,
    running: job?.status === "queued" || job?.status === "running",
    detail: job?.error ?? (stage ? t(`deleteStages.${stage}`) : undefined),
    startedAt: job?.status === "running" ? job.started_at : null,
    hasDetails,
    progress,
    tables,
    done,
    canContinue: paused || failed || (active && !job),
    label: statusLabel(),
  };
}

type Deletion = ReturnType<typeof useSourceDeletion>;

function DeletionElapsed({ startedAt }: { startedAt: string }) {
  const t = useTranslations("SourceCard");
  const now = useNow({ updateInterval: 1000 });
  const seconds = Math.floor((now.getTime() - Date.parse(startedAt)) / 1000);
  if (!Number.isFinite(seconds) || seconds < 0) return null;
  return <span className="text-muted-foreground tabular-nums">{t("deleteDetails.elapsed", { seconds })}</span>;
}

function DeletionDetails({ deletion }: { deletion: Deletion }) {
  const t = useTranslations("SourceCard");
  const { tables, done, progress } = deletion;
  const summary = tableSummary(tables);
  return (
    <Popover.Root>
      <Popover.Trigger asChild>
        <button
          type="button"
          aria-label={t("deleteProgress")}
          className={cn(
            badgeVariants({ variant: deletion.failed ? "destructive" : "secondary" }),
            "group shrink-0 gap-1 whitespace-nowrap px-1.5 tabular-nums hover:bg-accent focus-visible:ring-2 focus-visible:ring-ring",
          )}
        >
          {deletion.running && <Loader2 aria-hidden className="motion-safe:animate-spin" />}
          <span role="status">{deletion.label}</span>
          <ChevronDown aria-hidden className="group-data-[state=open]:rotate-180" />
        </button>
      </Popover.Trigger>
      <Popover.Portal>
        <Popover.Content
          aria-label={t("deleteProgress")}
          side="bottom" align="end" collisionPadding={12} sideOffset={8}
          className="z-50 max-h-[var(--radix-popover-content-available-height)] w-80 max-w-[calc(100vw-24px)] space-y-3 overflow-y-auto whitespace-normal rounded-xl border bg-popover p-4 text-xs text-popover-foreground shadow-lift"
        >
          <div className="flex items-center justify-between gap-2">
            <span className="text-sm font-medium">{progress && progress.partitions.length > 1
              ? t("deleteDetails.partition", { current: progress.partition, total: progress.partitions.length })
              : t("deleteProgress")}</span>
            {deletion.startedAt && <DeletionElapsed startedAt={deletion.startedAt} />}
          </div>
          {(deletion.canContinue || !tables.length) && deletion.detail && (
            <div className="break-words text-muted-foreground">{deletion.detail}</div>
          )}
          {tables.length > 0 && <>
            <div className="flex items-center justify-between gap-2 tabular-nums">
              <span className="font-medium">{t("deleteDetails.tables", { done, total: tables.length })}</span>
              {summary && <span className="text-muted-foreground">
                {t("deleteDetails.rows", { count: summary.count })} · {t("deleteDetails.duration", { ms: summary.ms })}
              </span>}
            </div>
            <div className="grid grid-cols-2 gap-2 tabular-nums">
              {tables.map((table, index) => (
                <div key={index} className="space-y-1 rounded-md bg-muted/60 px-2.5 py-2">
                  <div className="flex items-center justify-between gap-1 text-muted-foreground">
                    {t(`deleteDetails.${table.kind}`)}
                    {table.status === "deleted" && <Check aria-hidden className="size-3.5 shrink-0 text-success" />}
                  </div>
                  {table.status === "deleted" ? (
                    <div className="flex flex-wrap items-baseline justify-between gap-x-1">
                      <span className="font-medium">{table.deleted_rows == null
                        ? t("deleteDetails.confirmed") : t("deleteDetails.rows", { count: table.deleted_rows })}</span>
                      {table.elapsed_ms != null && <span className="text-[11px] text-muted-foreground">
                        {t("deleteDetails.duration", { ms: table.elapsed_ms })}
                      </span>}
                    </div>
                  ) : <span className="block text-muted-foreground">{t(`deleteDetails.${table.status}`)}</span>}
                </div>
              ))}
            </div>
          </>}
        </Popover.Content>
      </Popover.Portal>
    </Popover.Root>
  );
}

export function SourceDeletionStatus({ deletion }: { deletion: Deletion }) {
  const t = useTranslations("SourceCard");
  if (!deletion.active) return null;
  const status = deletion.hasDetails
    ? <DeletionDetails deletion={deletion} />
    : deletion.canContinue ? (
      <span role="status" title={deletion.detail} className={deletion.failed ? "text-destructive" : undefined}>
        {deletion.label}
      </span>
    ) : (
      <Badge role="status" aria-label={t("deleteProgress")} title={deletion.detail} className="shrink-0 whitespace-nowrap">
        {deletion.running && <Loader2 aria-hidden className="motion-safe:animate-spin" />}
        {deletion.label}
      </Badge>
    );
  if (!deletion.canContinue) return status;
  return (
    <div className="flex shrink-0 items-center gap-1 whitespace-nowrap text-xs text-muted-foreground">
      {status}
      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            type="button"
            variant="outline"
            size="icon"
            className="size-6"
            aria-label={t("continueDelete")}
            disabled={deletion.busy}
            onClick={() => void deletion.submit()}
          >
            {deletion.busy ? <Loader2 aria-hidden className="motion-safe:animate-spin" /> : <Play aria-hidden />}
          </Button>
        </TooltipTrigger>
        <TooltipContent>{t("continueDelete")}</TooltipContent>
      </Tooltip>
    </div>
  );
}
