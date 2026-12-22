"use client";

import * as React from "react";
import { AlertCircle, CheckCircle2, Circle, Download, Package } from "lucide-react";
import { type Messages, useTranslations } from "next-intl";

import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Spinner } from "@/components/ui/spinner";
import { api } from "@/lib/api";
import {
  isKnowledgeBundleTransferPending,
  knowledgeBundleArtifactFilename,
  normalizedKnowledgeBundleStatus,
} from "@/lib/knowledge-bundle";
import type { KnowledgeBundleTransfer, Source } from "@/lib/types";
import { cn } from "@/lib/utils";
import { useKnowledgeBundleTransferPolling } from "./knowledge-bundle-transfer";

function errorMessage(error: unknown, fallback: string) {
  return error instanceof Error && error.message ? error.message : fallback;
}

function triggerBrowserDownload(blob: Blob, filename: string) {
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = filename;
  document.body.appendChild(anchor);
  anchor.click();
  anchor.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 1000);
}

type TaskState = "pending" | "in_progress" | "done" | "failed";

interface ExportTask {
  id: string;
  label: string;
  state: TaskState;
  detail?: string;
}

type ProgressUnits = ReadonlyMap<string, `units.${keyof Messages["KnowledgeBundle"]["units"]}`>;

const snapshotUnits: ProgressUnits = new Map([
  ["documents", "units.documents"],
  ["chunks", "units.chunks"],
  ["entities", "units.entities"],
  ["events", "units.events"],
  ["event_entities", "units.eventEntities"],
] as const);

const vectorUnits: ProgressUnits = new Map([
  ["chunk.heading", "units.chunkHeadingVector"],
  ["chunk.content", "units.chunkContentVector"],
  ["event.title", "units.eventTitleVector"],
  ["event.content", "units.eventContentVector"],
  ["entity.name", "units.entityNameVector"],
  ["event_entity.relation", "units.relationVector"],
] as const);

export function KnowledgeBundleExportDialog({
  open,
  onOpenChange,
  sources,
  allSources,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  sources: Source[];
  allSources: boolean;
}) {
  const t = useTranslations("KnowledgeBundle");
  const [includeOriginals, setIncludeOriginals] = React.useState(true);
  const [includeVectors, setIncludeVectors] = React.useState(true);
  const [transfer, setTransfer] = React.useState<KnowledgeBundleTransfer | null>(null);
  const [submitting, setSubmitting] = React.useState(false);
  const [cancelling, setCancelling] = React.useState(false);
  const [cancelFailed, setCancelFailed] = React.useState(false);
  const [downloading, setDownloading] = React.useState(false);
  const [downloaded, setDownloaded] = React.useState(false);
  const [error, setError] = React.useState<unknown | null>(null);
  const autoDownloadAttempt = React.useRef<string | null>(null);
  const download = React.useRef<AbortController | null>(null);
  const submission = React.useRef<Promise<KnowledgeBundleTransfer> | null>(null);

  React.useEffect(() => {
    if (open) return () => download.current?.abort();
    setIncludeOriginals(true);
    setIncludeVectors(true);
    setTransfer(null);
    setSubmitting(false);
    setCancelling(false);
    setCancelFailed(false);
    setDownloading(false);
    setDownloaded(false);
    setError(null);
    autoDownloadAttempt.current = null;
  }, [open]);

  const reportPollingError = React.useCallback((reason: unknown | null) => {
    setError(reason);
  }, []);
  useKnowledgeBundleTransferPolling({
    open: open && !cancelling,
    transfer,
    onTransfer: setTransfer,
    onError: reportPollingError,
  });

  const status = transfer ? normalizedKnowledgeBundleStatus(transfer.status) : null;
  const pending = status ? isKnowledgeBundleTransferPending(status) : false;
  const ready = status === "READY";

  const skippedSources = transfer?.skipped_sources ?? [];
  const warningCounts = React.useMemo(() => {
    let missingOriginals = 0;
    let vectorsUnavailable = 0;
    let missingImageVectors = 0;
    for (const warning of transfer?.warnings ?? []) {
      if (warning?.code === "original_missing") missingOriginals += 1;
      else if (warning?.code === "vectors_unavailable") vectorsUnavailable += 1;
      else if (warning?.code === "image_vectors_missing") missingImageVectors += warning.count ?? 0;
    }
    return { missingOriginals, vectorsUnavailable, missingImageVectors };
  }, [transfer?.warnings]);

  const detail = status === "QUEUED" ? undefined : transfer?.progress_detail;
  const buildingSource = status === "EXPORTING" && detail?.phase === "snapshot_complete";
  const tasks = React.useMemo<ExportTask[]>(() => {
    if (!transfer || !status) return [];
    const { phase, kind, completed, total, completed_sources, total_sources } = detail ?? {};
    const failed = status === "FAILED" || status === "CANCELLED" || status === "EXPIRED";
    const scanning = phase === "snapshot" && !kind && typeof completed_sources === "number";
    const prepared = transfer.sources.length || total_sources || sources.length;
    const busy = t("taskInProgress");

    const progress = (units: ProgressUnits) => {
      if (typeof completed !== "number" || typeof total !== "number" || total <= 0) return busy;
      const unit = units.get(String(kind));
      return unit ? t("taskProgress", { unit: t(unit), completed, total }) : busy;
    };

    const list: ExportTask[] = [];
    function add(id: string, label: string, done: boolean, doneText: string, current?: string, waiting?: string) {
      if (done) list.push({ id, label, state: "done", detail: doneText });
      else if (!current) list.push({ id, label, state: "pending", detail: waiting });
      else if (failed) list.push({ id, label, state: "failed", detail: t(`status.${status}`) });
      else list.push({ id, label, state: "in_progress", detail: current });
    }

    const hashing = phase === "hashing" || phase === "complete";
    const preparingZip = phase === "originals_complete" && total_sources && completed_sources === total_sources;
    const packaging = ready || hashing || status === "PACKAGING" || phase === "packaging" || Boolean(preparingZip);
    const sourceDone = packaging || phase === "originals_complete";
    const textVectorsDone = phase === "snapshot_complete" || phase === "originals";
    const snapshotDone = sourceDone || textVectorsDone || phase === "image_vectors" || phase === "vectors";
    const extracting = phase === "snapshot" || (!phase && status === "EXPORTING");
    const initializing = scanning || status === "QUEUED" || (failed && !phase);
    const scanProgress = scanning && total_sources
      ? t("taskProgress", { unit: t("units.sources"), completed: completed_sources, total: total_sources })
      : busy;

    add("init", t("taskInitLabel"), !initializing, t("taskInitDone", { count: prepared }), scanProgress);
    add("snapshot", t("taskSnapshotLabel"), snapshotDone, t("taskSnapshotDone"),
      extracting && !initializing ? progress(snapshotUnits) : undefined);

    if (transfer.include_vectors) {
      // Image vectors are captured from the archived originals, after the OCTX vectors.
      const vectorsDone = sourceDone || (textVectorsDone && !transfer.include_originals);
      const current = phase === "vectors" ? progress(vectorUnits)
        : phase === "image_vectors" ? t("taskImageVectors")
          : undefined;
      add("vectors", t("taskVectorsLabel"), vectorsDone, t("taskVectorsDone"), current,
        textVectorsDone ? t("taskWaitingImages") : undefined);
    }
    if (transfer.include_originals) {
      add("originals", t("taskOriginalsLabel"), sourceDone || phase === "image_vectors", t("taskOriginalsDone"),
        phase === "originals" ? busy : undefined);
    }
    add("packaging", t("taskPackagingLabel"), ready || hashing, t("taskPackagingDone"),
      packaging ? busy : undefined);
    add("ready", t("taskReadyLabel"), ready, t("taskReadyDone"), hashing ? t("taskHashing") : undefined);
    return list;
  }, [detail, ready, sources.length, status, t, transfer]);

  const startExport = async () => {
    if (submission.current || cancelling || pending || sources.length === 0) return;
    setSubmitting(true);
    setCancelFailed(false);
    setError(null);
    setDownloaded(false);
    autoDownloadAttempt.current = null;
    try {
      submission.current = api.exportKnowledgeBundle({
        ...(allSources ? { all_sources: true } : { source_ids: sources.map((source) => source.id) }),
        include_originals: includeOriginals,
        include_vectors: includeVectors,
      });
      setTransfer(await submission.current);
    } catch (reason) {
      setError(reason);
    } finally {
      submission.current = null;
      setSubmitting(false);
    }
  };

  const closeDialog = async () => {
    if (cancelling) return;
    download.current?.abort();
    if (submission.current || pending) {
      setCancelling(true);
      setCancelFailed(false);
      setError(null);
      try {
        // The server can already have accepted the POST before its ID reaches us.
        const current = submission.current ? await submission.current : transfer;
        if (current && isKnowledgeBundleTransferPending(current.status)) {
          autoDownloadAttempt.current = current.id;
          await api.cancelKnowledgeBundleExport(current.id);
        }
      } catch {
        setCancelFailed(true);
        setCancelling(false);
        return;
      }
    }
    onOpenChange(false);
  };

  const downloadArtifact = React.useCallback(async () => {
    if (!transfer || normalizedKnowledgeBundleStatus(transfer.status) !== "READY") return;
    const controller = new AbortController();
    download.current = controller;
    setDownloading(true);
    setError(null);
    try {
      const blob = await api.downloadKnowledgeBundleArtifact(transfer.id, controller.signal);
      if (controller.signal.aborted) return;
      triggerBrowserDownload(blob, knowledgeBundleArtifactFilename(transfer));
      setDownloaded(true);
    } catch (reason) {
      if (!controller.signal.aborted) setError(reason);
    } finally {
      if (download.current === controller) {
        download.current = null;
        setDownloading(false);
      }
    }
  }, [transfer]);

  React.useEffect(() => {
    if (!open || cancelling || !transfer || !ready || autoDownloadAttempt.current === transfer.id) return;
    autoDownloadAttempt.current = transfer.id;
    void downloadArtifact();
  }, [cancelling, downloadArtifact, open, ready, transfer]);

  return (
    <Dialog open={open} onOpenChange={(next) => next ? onOpenChange(true) : void closeDialog()}>
      <DialogContent className="flex max-h-[calc(100svh-2rem)] max-w-xl flex-col gap-0 overflow-hidden p-0">
        <DialogHeader className="shrink-0 border-b px-6 pb-5 pr-12 pt-6">
          <div className="mb-2 grid size-10 place-items-center rounded-lg border bg-muted/50">
            <Package className="size-5" aria-hidden="true" />
          </div>
          <DialogTitle>{t("exportTitle")}</DialogTitle>
          <DialogDescription className="leading-6">
            {allSources
              ? t("exportDescriptionAll", { count: sources.length })
              : t("exportDescriptionSelected", { count: sources.length })}
          </DialogDescription>
        </DialogHeader>

        <div className="min-h-0 flex-1 space-y-5 overflow-y-auto px-6 py-5">
          <section aria-labelledby="knowledge-bundle-export-sources">
            <div className="mb-2 flex items-center justify-between gap-3">
              <h3 id="knowledge-bundle-export-sources" className="text-sm font-medium">
                {t("exportSources")}
              </h3>
              <span className="text-xs text-muted-foreground">
                {t("sourceCount", { count: sources.length })}
              </span>
            </div>
            <ul className="max-h-36 space-y-1 overflow-y-auto rounded-lg border bg-muted/15 p-2">
              {sources.map((source) => (
                <li key={source.id} className="flex min-w-0 items-center gap-3 rounded-md px-2 py-1.5 text-sm">
                  <span className="min-w-0 flex-1 truncate">{source.name}</span>
                  <span className="shrink-0 text-xs text-muted-foreground">
                    {t("documentCount", { count: source.document_count })}
                  </span>
                </li>
              ))}
            </ul>
          </section>

          <fieldset className="space-y-3" disabled={Boolean(transfer) || submitting}>
            <legend className="mb-2 text-sm font-medium">{t("packageOptions")}</legend>
            <div className="flex items-start gap-3 rounded-lg border p-3.5">
              <Checkbox
                id="knowledge-bundle-include-originals"
                checked={includeOriginals}
                onCheckedChange={(value) => setIncludeOriginals(value === true)}
                className="mt-0.5"
              />
              <label htmlFor="knowledge-bundle-include-originals" className="cursor-pointer text-sm">
                <span className="block font-medium">{t("includeOriginals")}</span>
                <span className="mt-1 block text-xs leading-5 text-muted-foreground">
                  {t("includeOriginalsHint")}
                </span>
              </label>
            </div>
            <div className="flex items-start gap-3 rounded-lg border p-3.5">
              <Checkbox
                id="knowledge-bundle-include-vectors"
                checked={includeVectors}
                onCheckedChange={(value) => setIncludeVectors(value === true)}
                className="mt-0.5"
              />
              <label htmlFor="knowledge-bundle-include-vectors" className="cursor-pointer text-sm">
                <span className="block font-medium">{t("includeVectors")}</span>
                <span className="mt-1 block text-xs leading-5 text-muted-foreground">
                  {t(includeVectors && !includeOriginals ? "imagesExcluded" : "includeVectorsHint")}
                </span>
              </label>
            </div>
          </fieldset>

          {transfer && (
            <section
              className="space-y-3 rounded-lg border bg-muted/20 p-4"
              aria-labelledby="knowledge-bundle-export-tasks"
            >
              <div className="flex items-center justify-between gap-2 border-b pb-2 text-sm">
                <span id="knowledge-bundle-export-tasks" className="font-medium text-foreground">
                  {t("tasksTitle")}
                </span>
                <span className="flex items-center gap-1 text-right text-xs text-muted-foreground">
                  {buildingSource && <Spinner className="size-3 shrink-0" />}
                  {detail?.source_index && detail.total_sources && detail.total_sources > 1 &&
                    t("sourcePosition", { current: detail.source_index, total: detail.total_sources })}
                  {ready ? t("taskReadyDone") : buildingSource
                    ? t("taskBuildingSource") : status ? t(`status.${status}`) : null}
                </span>
              </div>
              <ul className="space-y-2">
                {tasks.map((task) => (
                  <li key={task.id} className="flex flex-wrap items-center justify-between gap-x-3 gap-y-1 text-sm">
                    <div className="flex min-w-0 items-center gap-2.5">
                      {task.state === "done" && (
                        <CheckCircle2 className="size-4 shrink-0 text-emerald-600 dark:text-emerald-400" aria-hidden="true" />
                      )}
                      {task.state === "in_progress" && (
                        <Spinner className="size-4 shrink-0 text-primary" />
                      )}
                      {task.state === "pending" && (
                        <Circle className="size-4 shrink-0 text-muted-foreground/35" aria-hidden="true" />
                      )}
                      {task.state === "failed" && (
                        <AlertCircle className="size-4 shrink-0 text-destructive" aria-hidden="true" />
                      )}
                      <span
                        className={cn(
                          "truncate",
                          task.state === "done" && "text-foreground font-medium",
                          task.state === "in_progress" && "text-primary font-medium",
                          task.state === "pending" && "text-muted-foreground",
                          task.state === "failed" && "text-destructive font-medium",
                        )}
                      >
                        {task.label}
                      </span>
                    </div>
                    <span className="ml-auto text-right text-xs text-muted-foreground tabular-nums">
                      {task.detail ?? (task.state === "pending" ? t("taskWaiting") : null)}
                    </span>
                  </li>
                ))}
              </ul>
              {ready && downloaded && (
                <p className="border-t pt-2 text-xs text-emerald-700 dark:text-emerald-400" aria-live="polite">
                  {t("downloadStarted")}
                </p>
              )}
            </section>
          )}

          {transfer && (skippedSources.length > 0 || Object.values(warningCounts).some((count) => count > 0)) && (
            <section
              className="space-y-2 rounded-lg border border-amber-500/40 bg-amber-500/5 p-4 text-sm"
              aria-labelledby="knowledge-bundle-export-notes"
            >
              <div className="flex items-center gap-2 font-medium text-amber-700 dark:text-amber-400">
                <AlertCircle className="size-4 shrink-0" aria-hidden="true" />
                <span id="knowledge-bundle-export-notes">{t("exportNotesTitle")}</span>
              </div>
              {skippedSources.length > 0 && (
                <div className="space-y-1">
                  <p className="text-muted-foreground">
                    {t("skippedSourcesHint", { count: skippedSources.length })}
                  </p>
                  <ul className="list-disc space-y-0.5 pl-5 text-xs text-muted-foreground">
                    {skippedSources.map((item) => (
                      <li key={item.source_id ?? item.name}>{item.name ?? item.source_id}</li>
                    ))}
                  </ul>
                </div>
              )}
              {warningCounts.missingOriginals > 0 && (
                <p className="text-muted-foreground">
                  {t("missingOriginalsHint", { count: warningCounts.missingOriginals })}
                </p>
              )}
              {warningCounts.vectorsUnavailable > 0 && (
                <p className="text-muted-foreground">
                  {t("vectorsUnavailableHint", { count: warningCounts.vectorsUnavailable })}
                </p>
              )}
              {warningCounts.missingImageVectors > 0 && (
                <p className="text-muted-foreground">
                  {t("missingImageVectors", { count: warningCounts.missingImageVectors })}
                </p>
              )}
            </section>
          )}

          {error !== null && (
            <p role="alert" className="rounded-md bg-destructive/8 px-3 py-2 text-sm text-destructive">
              {errorMessage(error, pending ? t("pollingFailed") : t("exportFailed"))}
            </p>
          )}
          {(submitting || pending) && !cancelling && (
            <p role={cancelFailed ? "alert" : "status"} className={cancelFailed ? "text-sm text-destructive" : "text-sm text-muted-foreground"}>
              {cancelFailed ? t("cancelFailed") : t("cancelHint")}
            </p>
          )}
        </div>

        <DialogFooter className="shrink-0 border-t bg-muted/15 px-6 py-4">
          <Button type="button" variant="ghost" disabled={cancelling} onClick={() => void closeDialog()}>
            {cancelling ? t("cancelling") : submitting || pending ? t("cancelExport") : t("close")}
          </Button>
          {ready ? (
            <Button type="button" onClick={() => void downloadArtifact()} disabled={downloading || cancelling}>
              {downloading ? <Spinner /> : <Download />}
              {downloading ? t("downloading") : t("downloadAgain")}
            </Button>
          ) : (
            <Button
              type="button"
              onClick={() => void startExport()}
              disabled={submitting || cancelling || pending || sources.length === 0}
            >
              {(submitting || pending) && <Spinner />}
              {submitting || pending ? t("exporting") : t("startExport")}
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
