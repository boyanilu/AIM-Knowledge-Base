"use client";

import * as React from "react";
import { CheckCircle2, Download, Package } from "lucide-react";
import { useTranslations } from "next-intl";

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
import { Progress } from "@/components/ui/progress";
import { Spinner } from "@/components/ui/spinner";
import { api } from "@/lib/api";
import {
  isKnowledgeBundleTransferPending,
  knowledgeBundleArtifactFilename,
  knowledgeBundleProgressPercent,
  normalizedKnowledgeBundleStatus,
} from "@/lib/knowledge-bundle";
import type { KnowledgeBundleTransfer, Source } from "@/lib/types";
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
  const [downloading, setDownloading] = React.useState(false);
  const [downloaded, setDownloaded] = React.useState(false);
  const [error, setError] = React.useState<unknown | null>(null);
  const autoDownloadAttempt = React.useRef<string | null>(null);

  React.useEffect(() => {
    if (!open) return;
    setIncludeOriginals(true);
    setIncludeVectors(true);
    setTransfer(null);
    setSubmitting(false);
    setDownloading(false);
    setDownloaded(false);
    setError(null);
    autoDownloadAttempt.current = null;
  }, [open]);

  const reportPollingError = React.useCallback((reason: unknown | null) => {
    setError(reason);
  }, []);
  useKnowledgeBundleTransferPolling({
    open,
    transfer,
    onTransfer: setTransfer,
    onError: reportPollingError,
  });

  const status = transfer ? normalizedKnowledgeBundleStatus(transfer.status) : null;
  const pending = status ? isKnowledgeBundleTransferPending(status) : false;
  const ready = status === "READY";
  const progress = knowledgeBundleProgressPercent(transfer?.progress ?? 0);

  const startExport = async () => {
    if (submitting || pending || sources.length === 0) return;
    setSubmitting(true);
    setError(null);
    setDownloaded(false);
    autoDownloadAttempt.current = null;
    try {
      const next = await api.exportKnowledgeBundle({
        ...(allSources ? { all_sources: true } : { source_ids: sources.map((source) => source.id) }),
        include_originals: includeOriginals,
        include_vectors: includeVectors,
      });
      setTransfer(next);
    } catch (reason) {
      setError(reason);
    } finally {
      setSubmitting(false);
    }
  };

  const downloadArtifact = React.useCallback(async () => {
    if (!transfer || normalizedKnowledgeBundleStatus(transfer.status) !== "READY") return;
    setDownloading(true);
    setError(null);
    try {
      const blob = await api.downloadKnowledgeBundleArtifact(transfer.id);
      triggerBrowserDownload(blob, knowledgeBundleArtifactFilename(transfer));
      setDownloaded(true);
    } catch (reason) {
      setError(reason);
    } finally {
      setDownloading(false);
    }
  }, [transfer]);

  React.useEffect(() => {
    if (!open || !transfer || !ready || autoDownloadAttempt.current === transfer.id) return;
    autoDownloadAttempt.current = transfer.id;
    void downloadArtifact();
  }, [downloadArtifact, open, ready, transfer]);

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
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
                  {t("includeVectorsHint")}
                </span>
              </label>
            </div>
          </fieldset>

          {transfer && (
            <section className="rounded-lg border bg-muted/20 p-4" aria-labelledby="knowledge-bundle-export-progress">
              <div className="mb-2 flex items-center gap-2 text-sm">
                {pending && <Spinner className="size-4" />}
                {ready && <CheckCircle2 className="size-4 text-emerald-600" aria-hidden="true" />}
                <span id="knowledge-bundle-export-progress" className="min-w-0 flex-1 font-medium">
                  {status ? t(`status.${status}`) : null}
                </span>
                <span className="text-xs tabular-nums text-muted-foreground">{progress}%</span>
              </div>
              <Progress value={progress} aria-label={t("exportProgress")} />
              {ready && downloaded && (
                <p className="mt-2 text-xs text-emerald-700 dark:text-emerald-400" aria-live="polite">
                  {t("downloadStarted")}
                </p>
              )}
            </section>
          )}

          {error !== null && (
            <p role="alert" className="rounded-md bg-destructive/8 px-3 py-2 text-sm text-destructive">
              {errorMessage(error, pending ? t("pollingFailed") : t("exportFailed"))}
            </p>
          )}
        </div>

        <DialogFooter className="shrink-0 border-t bg-muted/15 px-6 py-4">
          <Button type="button" variant="ghost" onClick={() => onOpenChange(false)}>
            {t("close")}
          </Button>
          {ready ? (
            <Button type="button" onClick={() => void downloadArtifact()} disabled={downloading}>
              {downloading ? <Spinner /> : <Download />}
              {downloading ? t("downloading") : t("downloadAgain")}
            </Button>
          ) : (
            <Button
              type="button"
              onClick={() => void startExport()}
              disabled={submitting || pending || sources.length === 0}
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
