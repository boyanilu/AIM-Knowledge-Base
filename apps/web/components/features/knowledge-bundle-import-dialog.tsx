"use client";

import * as React from "react";
import { CheckCircle2, Database, FileArchive, PackageOpen, TriangleAlert, Upload } from "lucide-react";
import { useLocale, useTranslations } from "next-intl";

import { Button } from "@/components/ui/button";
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
import { formatBytes } from "@/lib/format";
import {
  detectKnowledgeBundleConflicts,
  isKnowledgeBundleTransferPending,
  isLegacyKnowledgeBundleFile,
  isSupportedKnowledgeBundleFile,
  knowledgeBundleProgressPercent,
  knowledgeBundleSources,
  normalizedKnowledgeBundleStatus,
} from "@/lib/knowledge-bundle";
import type {
  KnowledgeBundleImportDecision,
  KnowledgeBundleModel,
  KnowledgeBundleSource,
  KnowledgeBundleTransfer,
  Source,
} from "@/lib/types";
import { cn } from "@/lib/utils";
import { useKnowledgeBundleTransferPolling } from "./knowledge-bundle-transfer";

function errorMessage(error: unknown, fallback: string) {
  return error instanceof Error && error.message ? error.message : fallback;
}

function modelLabel(model: KnowledgeBundleModel) {
  return typeof model === "string" ? model : model.model;
}

function sourceIncludesOriginals(source: KnowledgeBundleSource, transfer: KnowledgeBundleTransfer) {
  return source.include_originals
    ?? source.includes_originals
    ?? source.originals_included
    ?? transfer.include_originals
    ?? transfer.includes_originals
    ?? transfer.manifest?.include_originals
    ?? transfer.manifest?.includes_originals;
}

function transferIncludesVectors(transfer: KnowledgeBundleTransfer) {
  return transfer.include_vectors
    ?? transfer.includes_vectors
    ?? transfer.manifest?.include_vectors
    ?? transfer.manifest?.includes_vectors;
}

export function KnowledgeBundleImportSummary({ transfer }: { transfer: KnowledgeBundleTransfer }) {
  const t = useTranslations("KnowledgeBundle");
  const sources = knowledgeBundleSources(transfer);
  const includesVectors = transferIncludesVectors(transfer);
  const globalExtractionModels = transfer.extraction_models ?? transfer.manifest?.extraction_models ?? [];
  const globalEmbeddingModels = transfer.embedding_models ?? transfer.manifest?.embedding_models ?? [];

  return (
    <section className="space-y-3" aria-labelledby="knowledge-bundle-import-summary">
      <div className="flex items-center justify-between gap-3">
        <h3 id="knowledge-bundle-import-summary" className="text-sm font-medium">
          {t("parsedSources")}
        </h3>
        <span className="text-xs text-muted-foreground">
          {t("sourceCount", { count: sources.length })}
        </span>
      </div>
      <div className="flex flex-wrap gap-2 text-xs">
        <span className="rounded-full border bg-muted/30 px-2.5 py-1">
          {sources.some((source) => sourceIncludesOriginals(source, transfer))
            ? t("originalsIncluded")
            : t("originalsMissing")}
        </span>
        <span className="rounded-full border bg-muted/30 px-2.5 py-1">
          {includesVectors ? t("vectorsIncluded") : t("vectorsMissing")}
        </span>
      </div>
      <ul className="max-h-52 space-y-2 overflow-y-auto pr-1">
        {sources.map((source, index) => {
          const embedding = source.embedding_model
            ? modelLabel(source.embedding_model)
            : globalEmbeddingModels.map(modelLabel).join("、");
          const extraction = source.extraction_model
            ? modelLabel(source.extraction_model)
            : source.extraction_models?.map(modelLabel).join("、")
              || globalExtractionModels.map(modelLabel).join("、");
          const documentCount = source.document_count ?? source.counts?.documents ?? source.documents?.length;
          const embeddingDimensions = source.embedding_dimensions
            ?? (source.embedding_model && typeof source.embedding_model !== "string"
              ? source.embedding_model.dimensions
              : undefined);
          return (
            <li key={source.source_id ?? source.id ?? `${source.name}-${index}`} className="rounded-lg border p-3.5">
              <div className="flex min-w-0 items-center gap-3">
                <div className="grid size-9 shrink-0 place-items-center rounded-md bg-muted text-muted-foreground">
                  <Database className="size-4" aria-hidden="true" />
                </div>
                <div className="min-w-0 flex-1">
                  <p className="truncate text-sm font-medium">{source.name}</p>
                  {documentCount !== undefined && (
                    <p className="mt-0.5 text-xs text-muted-foreground">
                      {t("documentCount", { count: documentCount })}
                    </p>
                  )}
                </div>
                <span className="shrink-0 text-xs text-muted-foreground">
                  {sourceIncludesOriginals(source, transfer)
                    ? t("originalsIncluded")
                    : t("originalsMissing")}
                </span>
              </div>
              <div className="mt-3 space-y-1 border-t pt-2.5 text-xs text-muted-foreground">
                <p className="break-words">
                  {t("extractionModel", { model: extraction || t("modelUnknown") })}
                </p>
                <p className="break-words">
                  {t("embeddingModel", { model: embedding || t("modelUnknown") })}
                  {embeddingDimensions ? ` · ${t("dimensions", { dimensions: embeddingDimensions })}` : null}
                </p>
              </div>
            </li>
          );
        })}
      </ul>
    </section>
  );
}

export function KnowledgeBundleImportDialog({
  open,
  onOpenChange,
  sources,
  onImported,
  onLegacyImport,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  sources: Source[];
  onImported: () => void;
  onLegacyImport: (file: File) => void | Promise<void>;
}) {
  const t = useTranslations("KnowledgeBundle");
  const locale = useLocale();
  const inputRef = React.useRef<HTMLInputElement>(null);
  const completionNotified = React.useRef<string | null>(null);
  const [file, setFile] = React.useState<File | null>(null);
  const [transfer, setTransfer] = React.useState<KnowledgeBundleTransfer | null>(null);
  const [uploading, setUploading] = React.useState(false);
  const [deciding, setDeciding] = React.useState(false);
  const [dragActive, setDragActive] = React.useState(false);
  const [action, setAction] = React.useState<KnowledgeBundleImportDecision["action"]>("create_new");
  const [error, setError] = React.useState<unknown | null>(null);

  React.useEffect(() => {
    if (!open) return;
    setFile(null);
    setTransfer(null);
    setUploading(false);
    setDeciding(false);
    setDragActive(false);
    setAction("create_new");
    setError(null);
    completionNotified.current = null;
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
  const conflicts = transfer ? detectKnowledgeBundleConflicts(transfer, sources) : [];
  const currentConflict = conflicts[0];
  const decisionRequired = status === "DECISION_REQUIRED";
  const targetSourceId = currentConflict?.targetSourceId;

  React.useEffect(() => {
    setAction("create_new");
  }, [transfer?.id]);

  React.useEffect(() => {
    if (!open || !transfer || !ready || completionNotified.current === transfer.id) return;
    completionNotified.current = transfer.id;
    onImported();
  }, [onImported, open, ready, transfer]);

  const startFile = async (nextFile: File) => {
    setError(null);
    if (!isSupportedKnowledgeBundleFile(nextFile)) {
      setError(new Error(t("invalidFile")));
      return;
    }
    if (isLegacyKnowledgeBundleFile(nextFile)) {
      await onLegacyImport(nextFile);
      onOpenChange(false);
      return;
    }

    setFile(nextFile);
    setTransfer(null);
    setUploading(true);
    completionNotified.current = null;
    try {
      const next = await api.uploadKnowledgeBundle(nextFile);
      setTransfer(next);
    } catch (reason) {
      setError(reason);
    } finally {
      setUploading(false);
    }
  };

  const decide = async () => {
    if (!transfer || deciding || (action === "overwrite" && !targetSourceId)) return;
    setDeciding(true);
    setError(null);
    try {
      const next = await api.decideKnowledgeBundleImport(transfer.id, {
        action,
        ...(action === "overwrite" && targetSourceId ? { target_source_id: targetSourceId } : {}),
      });
      setTransfer(next);
    } catch (reason) {
      setError(reason);
    } finally {
      setDeciding(false);
    }
  };

  const chooseAnother = () => {
    setFile(null);
    setTransfer(null);
    setError(null);
    setAction("create_new");
    completionNotified.current = null;
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="flex max-h-[calc(100svh-2rem)] max-w-2xl flex-col gap-0 overflow-hidden p-0">
        <DialogHeader className="shrink-0 border-b px-6 pb-5 pr-12 pt-6">
          <div className="mb-2 grid size-10 place-items-center rounded-lg border bg-muted/50">
            <PackageOpen className="size-5" aria-hidden="true" />
          </div>
          <DialogTitle>{t("importTitle")}</DialogTitle>
          <DialogDescription className="leading-6">{t("importDescription")}</DialogDescription>
        </DialogHeader>

        <div className="min-h-0 flex-1 space-y-5 overflow-y-auto px-6 py-5">
          <input
            ref={inputRef}
            id="knowledge-bundle-import-file"
            type="file"
            accept=".zip,.octx,application/zip,application/vnd.octx+zip"
            className="hidden"
            onChange={(event) => {
              const nextFile = event.target.files?.[0];
              event.target.value = "";
              if (nextFile) void startFile(nextFile);
            }}
          />

          {!file ? (
            <div
              id="knowledge-bundle-import-dropzone"
              className={cn(
                "grid min-h-48 place-items-center rounded-xl border border-dashed bg-muted/15 px-6 py-8 text-center transition-colors",
                dragActive && "border-primary bg-primary/5",
              )}
              onDragEnter={(event) => {
                event.preventDefault();
                setDragActive(true);
              }}
              onDragOver={(event) => {
                event.preventDefault();
                setDragActive(true);
              }}
              onDragLeave={(event) => {
                if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setDragActive(false);
              }}
              onDrop={(event) => {
                event.preventDefault();
                setDragActive(false);
                const nextFile = event.dataTransfer.files[0];
                if (nextFile) void startFile(nextFile);
              }}
            >
              <div className="flex max-w-sm flex-col items-center">
                <div className="grid size-12 place-items-center rounded-full border bg-background text-muted-foreground">
                  {uploading ? <Spinner className="size-5" /> : <Upload className="size-5" aria-hidden="true" />}
                </div>
                <p className="mt-4 text-sm font-medium">{t("dropHint")}</p>
                <p className="mt-1.5 text-xs leading-5 text-muted-foreground">{t("dropDescription")}</p>
                <Button type="button" variant="outline" size="sm" className="mt-4" onClick={() => inputRef.current?.click()}>
                  <FileArchive />
                  {t("chooseFile")}
                </Button>
              </div>
            </div>
          ) : (
            <div className="flex min-w-0 items-center gap-3 rounded-lg border bg-muted/20 p-3.5">
              <FileArchive className="size-5 shrink-0 text-muted-foreground" aria-hidden="true" />
              <div className="min-w-0 flex-1">
                <p className="truncate text-sm font-medium">{file.name}</p>
                <p className="mt-0.5 text-xs text-muted-foreground">{formatBytes(file.size, locale)}</p>
              </div>
              {uploading && <Spinner className="size-4" />}
              {!uploading && !pending && !deciding && (
                <Button type="button" variant="ghost" size="sm" onClick={chooseAnother}>
                  {t("chooseAnother")}
                </Button>
              )}
            </div>
          )}

          {transfer && <KnowledgeBundleImportSummary transfer={transfer} />}

          {transfer && currentConflict && (
            <div className="rounded-lg border border-amber-500/30 bg-amber-500/5 p-4">
              <p className="flex items-center gap-2 text-sm font-medium text-amber-800 dark:text-amber-300">
                <TriangleAlert className="size-4" aria-hidden="true" />
                {t("conflictTitle")}
              </p>
              <p className="mt-1.5 text-xs leading-5 text-muted-foreground">
                {t("conflictDescription", { name: currentConflict.source.name })}
              </p>
            </div>
          )}

          {transfer && decisionRequired && (
            <fieldset className="space-y-3" disabled={deciding}>
              <legend className="mb-2 text-sm font-medium">{t("decisionLegend")}</legend>
              <label className="flex cursor-pointer items-start gap-3 rounded-lg border p-3.5 has-checked:border-primary/60 has-checked:bg-primary/5">
                <input
                  type="radio"
                  name="knowledge-bundle-import-action"
                  value="create_new"
                  checked={action === "create_new"}
                  onChange={() => setAction("create_new")}
                  className="mt-1"
                />
                <span>
                  <span className="block text-sm font-medium">{t("createNew")}</span>
                  <span className="mt-1 block text-xs leading-5 text-muted-foreground">{t("createNewHint")}</span>
                </span>
              </label>
              <label className={cn(
                "flex items-start gap-3 rounded-lg border p-3.5 has-checked:border-primary/60 has-checked:bg-primary/5",
                targetSourceId ? "cursor-pointer" : "opacity-50",
              )}>
                <input
                  type="radio"
                  name="knowledge-bundle-import-action"
                  value="overwrite"
                  checked={action === "overwrite"}
                  disabled={!targetSourceId}
                  onChange={() => setAction("overwrite")}
                  className="mt-1"
                />
                <span>
                  <span className="block text-sm font-medium">{t("overwrite")}</span>
                  <span className="mt-1 block text-xs leading-5 text-muted-foreground">
                    {t("overwriteHint", { name: currentConflict?.existingSource?.name ?? currentConflict?.source.name ?? "" })}
                  </span>
                </span>
              </label>
            </fieldset>
          )}

          {transfer && (
            <section className="rounded-lg border bg-muted/20 p-4" aria-labelledby="knowledge-bundle-import-progress">
              <div className="mb-2 flex items-center gap-2 text-sm">
                {(pending || uploading) && <Spinner className="size-4" />}
                {ready && <CheckCircle2 className="size-4 text-emerald-600" aria-hidden="true" />}
                <span id="knowledge-bundle-import-progress" className="min-w-0 flex-1 font-medium">
                  {status ? t(`status.${status}`) : null}
                </span>
                <span className="text-xs tabular-nums text-muted-foreground">{progress}%</span>
              </div>
              <Progress value={progress} aria-label={t("importProgress")} />
              {ready && <p className="mt-2 text-xs text-emerald-700 dark:text-emerald-400">{t("importComplete")}</p>}
            </section>
          )}

          {error !== null && (
            <p role="alert" className="rounded-md bg-destructive/8 px-3 py-2 text-sm text-destructive">
              {errorMessage(error, pending ? t("pollingFailed") : t("importFailed"))}
            </p>
          )}
        </div>

        <DialogFooter className="shrink-0 border-t bg-muted/15 px-6 py-4">
          <Button type="button" variant="ghost" onClick={() => onOpenChange(false)}>
            {t("close")}
          </Button>
          {decisionRequired && (
            <Button
              type="button"
              onClick={() => void decide()}
              disabled={deciding || (action === "overwrite" && !targetSourceId)}
            >
              {deciding && <Spinner />}
              {deciding ? t("deciding") : action === "overwrite" ? t("overwrite") : t("createNew")}
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
