"use client";

import * as React from "react";
import { CheckCircle2, CircleX, Database, FileArchive, PackageOpen, TriangleAlert, Upload } from "lucide-react";
import { useLocale, useTranslations } from "next-intl";
import Link from "next/link";

import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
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
import { api, ApiError } from "@/lib/api";
import { notifySourceProvisioned } from "@/lib/document-events";
import { formatBytes } from "@/lib/format";
import {
  isKnowledgeBundleTransferPending,
  isLegacyKnowledgeBundleFile,
  isSupportedKnowledgeBundleFile,
  knowledgeBundleProgressPercent,
  normalizedKnowledgeBundleStatus,
} from "@/lib/knowledge-bundle";
import { settingsTabHref } from "@/lib/settings-config";
import type {
  FailedBundleImport,
  KnowledgeBundleImportDecision,
  KnowledgeBundleImageIndex,
  KnowledgeBundleModel,
  KnowledgeBundleSegment,
  KnowledgeBundleSource,
  KnowledgeBundleTransfer,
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
  return source.originals_included ?? transfer.include_originals;
}

function importStageKey(phase?: string) {
  switch (phase) {
    case "building_plan": return "planStage";
    case "restoring_structure": return "graphStage";
    case "restoring_vectors": return "vectorStage";
    case "restoring_images": return "imageStage";
    case "activating": return "failure.activation";
    default: return "failure.import";
  }
}

function reuploadMessage(code?: string) {
  switch (code) {
    case "knowledge_bundle_reupload_required": return "reuploadRequired";
    case "knowledge_bundle_restore_config_changed": return "failure.changed";
    case "knowledge_bundle_target_changed": return "failure.target";
    case "octx_invalid_package":
    case "knowledge_bundle_invalid": return "failure.invalid";
    case "octx_resource_limit": return "failure.limit";
    case "knowledge_bundle_unsupported": return "failure.unsupported";
    case "knowledge_bundle_integrity": return "failure.integrity";
  }
}

function isCount(value: unknown): value is number {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0;
}

function ImportFailure({ transfer }: { transfer: KnowledgeBundleTransfer }) {
  const t = useTranslations("KnowledgeBundle");
  const { error, progress_detail: progress } = transfer;
  const code = error?.code;
  const stage = error?.stage === "octx_validate" || (!progress?.phase && transfer.progress === 0.02)
    ? t("failure.preflight") : t(importStageKey(progress?.phase));
  const restart = reuploadMessage(code);
  const schema = code === "vector_schema_dimension_mismatch" || code === "vector_schema_incompatible";
  const changed = progress?.restore_config_changed === true;

  // Older servers can return raw filesystem, SQL or upstream exception messages.
  function reason() {
    if (restart) return t(restart);
    const { index_dimensions: actual, expected_dimensions: expected, missing_files, invalid_paths } = error?.details ?? {};
    switch (code) {
      case "vector_schema_dimension_mismatch":
        return isCount(actual) && isCount(expected) && actual > 0 && expected > 0 && actual !== expected
          ? t("failure.dimensions", { actual, expected }) : t("failure.mismatch");
      case "vector_schema_incompatible": return t("failure.schema");
      case "knowledge_bundle_images_incomplete":
        return isCount(missing_files) && isCount(invalid_paths) && missing_files + invalid_paths > 0
          ? t("failure.imageCounts", { missing: missing_files, invalid: invalid_paths }) : t("failure.images");
      case "knowledge_bundle_path_too_long": return t("failure.path");
      case "configuration_error": return t("failure.configuration");
      case "service_unavailable": return t("failure.unavailable");
      case "upstream_error": return t("failure.upstream");
      case "conflict": return t("failure.conflict");
      case "octx_recovery_attempts_exhausted": return t("failure.exhausted");
      case "octx_recovery_job_missing": return t("failure.missingJob");
      default: return t("failure.unknown");
    }
  }

  return (
    <div className="mt-2 space-y-1 text-sm leading-5" aria-live="polite">
      <p className="break-words">{t("failure.atStage", { stage })} {reason()}</p>
      {error?.job_id && /^[a-f0-9]{32}$/.test(error.job_id) && (
        <p className="break-all text-xs">{t("failure.job", { id: error.job_id })}</p>
      )}
      {code === "knowledge_bundle_images_incomplete" && <p className="text-xs">{t("failure.checkImages")}</p>}
      {(schema || changed || code === "configuration_error") && (
        <Link className="font-medium underline underline-offset-2" href={settingsTabHref("model", "embedding")} prefetch={false}>
          {t("failure.openSettings")}
        </Link>
      )}
      {!restart && changed && <p className="text-xs">{t("failure.changed")}</p>}
      {!restart && !schema && !changed && progress?.can_resume === true && (
        <p className="text-xs text-muted-foreground">{t("retrySameZip")}</p>
      )}
    </div>
  );
}

function FailedImports({ onDiscard }: { onDiscard: (id: string) => void }) {
  const t = useTranslations("KnowledgeBundle.discard");
  const locale = useLocale();
  const [items, setItems] = React.useState<FailedBundleImport[]>();
  const [selected, setSelected] = React.useState<FailedBundleImport>();
  const [loading, setLoading] = React.useState(false);
  const [error, setError] = React.useState(false);

  async function load() {
    setLoading(true);
    setError(false);
    try {
      setItems(await api.listFailedBundleImports());
    } catch {
      setError(true);
    } finally {
      setLoading(false);
    }
  }

  async function discard() {
    if (!selected) return;
    setError(false);
    try {
      await api.discardFailedBundleImport(selected.id);
      setItems(items?.filter(item => item.id !== selected.id));
      onDiscard(selected.id);
    } catch {
      setError(true);
    }
  }

  const label = (item: FailedBundleImport) =>
    `${item.source_name || item.id} · ${new Date(item.created_at).toLocaleString(locale)}`;

  return (
    <div className="space-y-2 text-sm">
      <Button variant="link" size="sm" className="h-auto p-0" disabled={loading} onClick={load}>
        {loading && <Spinner />}{t("manage")}
      </Button>
      {error && <p role="alert" className="text-destructive">{t("error")}</p>}
      {items?.length === 0 && !error && <p role="status">{t("empty")}</p>}
      {items?.map(item => (
        <div key={item.id} className="flex items-center gap-2">
          <span className="min-w-0 flex-1 break-words">{label(item)}</span>
          <Button size="sm" variant="outline" disabled={loading} onClick={() => setSelected(item)}>
            {t("action")}
          </Button>
        </div>
      ))}
      <ConfirmDialog
        open={!!selected}
        onOpenChange={open => { if (!open) setSelected(undefined); }}
        title={t("confirm")}
        description={selected && t("warning", { name: label(selected) })}
        confirmLabel={t("delete")}
        onConfirm={discard}
      />
    </div>
  );
}

function SavedSegments({ detail }: { detail: KnowledgeBundleSegment }) {
  const t = useTranslations("KnowledgeBundle");
  const { phase, completed_records, total_records, completed_segments, total_segments } = detail;
  if (!total_segments || completed_segments == null || !total_records || completed_records == null) return null;
  const stage = t(importStageKey(phase));
  return (
    <div className="mt-2.5 flex flex-wrap items-center justify-between gap-x-3 gap-y-1 text-xs tabular-nums text-muted-foreground">
      <span>
        {detail.total_sources && detail.total_sources > 1 &&
          t("sourcePosition", { current: detail.source_index ?? 1, total: detail.total_sources })}
        {t("segmentPosition", { stage, done: completed_segments, total: total_segments })}
      </span>
      <span>{t("savedRows", { done: completed_records, total: total_records })}</span>
    </div>
  );
}

const imageRebuildReasons = [
  "legacy_fingerprint_mismatch", "model_mismatch", "model_version_mismatch",
  "schema_dimension_mismatch", "request_dimension_mismatch", "recipe_mismatch",
  "input_changed", "vector_missing", "reuse_disabled", "reset_requested",
] as const;

function ImageIndexSummary({ images, reset, status }: {
  images: KnowledgeBundleImageIndex;
  reset: boolean;
  status: KnowledgeBundleTransfer["status"];
}) {
  const t = useTranslations("KnowledgeBundle");
  if (images.status === "empty") return null;
  if (images.status === "no_originals") return <p>{t("imagesUnavailable")}</p>;
  if (images.status === "disabled") return <p>{t("imagesDisabled", { total: images.total })}</p>;
  const complete = status === "READY";
  const reused = reset && !complete ? 0 : images.reused;
  const rebuilt = images.total - reused;
  const reasons = reset && !complete ? { reset_requested: rebuilt } : images.rebuild_reasons;
  const codes = imageRebuildReasons.filter((code) => (reasons?.[code] ?? 0) > 0);
  return (
    <div className="space-y-1" aria-live="polite">
      <p className="font-medium text-foreground">
        {t(complete ? "imagesRestored" : "imagesPreview", { total: images.total, reused, rebuilt })}
      </p>
      {rebuilt > 0 && reasons && codes.length > 0 && (
        <ul className="list-disc space-y-0.5 pl-4">
          {codes.map((code) => (
            <li key={code}>{t(`imageRebuildReasons.${code}`, { count: reasons[code] })}</li>
          ))}
        </ul>
      )}
      {status === "DECISION_REQUIRED" && rebuilt > 0 && (
        <p className="text-amber-800 dark:text-amber-300">{t("imageRebuildCost")}</p>
      )}
    </div>
  );
}

export function KnowledgeBundleImportSummary({ transfer, resetVectors = transfer.reset_vectors }: {
  transfer: KnowledgeBundleTransfer;
  resetVectors?: boolean;
}) {
  const t = useTranslations("KnowledgeBundle");
  const sources = transfer.sources;
  const includesVectors = transfer.include_vectors;
  const status = normalizedKnowledgeBundleStatus(transfer.status);
  const complete = status === "READY";
  const reset = resetVectors && !complete;
  const rebuildCount = sources.reduce((sum, { vector_counts: counts }) =>
    sum + (counts ? (reset ? counts.total : counts.rebuilt) : 0), 0);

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
      {status === "DECISION_REQUIRED" && rebuildCount > 0 && (
        <p aria-live="polite" className="text-xs leading-5 text-amber-800 dark:text-amber-300">
          {t("vectorRebuildCost", { count: rebuildCount })}
        </p>
      )}
      <ul className="max-h-52 space-y-2 overflow-y-auto pr-1">
        {sources.map((source, index) => {
          const embedding = source.embedding_model ? modelLabel(source.embedding_model) : "";
          const extraction = source.extraction_model
            ? modelLabel(source.extraction_model)
            : (source.extraction_models?.map(modelLabel).join("、") ?? "");
          const documentCount = source.document_count ?? source.counts?.documents ?? source.documents?.length;
          const embeddingDimensions =
            source.embedding_model && typeof source.embedding_model !== "string"
              ? source.embedding_model.dimensions
              : undefined;
          const counts = source.vector_counts;
          const showStatus = !counts || (!complete && source.vector_status !== "compatible" && source.vector_status !== "partial");
          const hasPartialVectorCounts = source.vector_status === "partial"
            && source.vector_reuse_roles !== undefined
            && source.vector_rebuild_roles !== undefined;
          const vectorStatusKey = source.vector_status === "disabled"
            ? source.vector_identity_status === "compatible"
              ? "disabledCompatible"
              : source.vector_identity_status === "partial"
                ? "disabledPartial"
                : "disabled"
            : hasPartialVectorCounts
              ? "partialWithCounts"
              : source.vector_status ?? "missing";
          return (
            <li key={source.source_id ?? source.id ?? index} className="rounded-lg border p-3.5">
              <div className="flex min-w-0 items-center gap-3">
                <div className="grid size-9 shrink-0 place-items-center rounded-md bg-muted text-muted-foreground">
                  <Database className="size-4" aria-hidden="true" />
                </div>
                <div className="min-w-0 flex-1">
                  <p className="truncate text-sm font-medium">{source.name ?? source.source_id}</p>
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
                {counts && (
                  <p className="font-medium tabular-nums text-foreground">
                    {t(complete ? "vectorsRestored" : "vectorsPreview", {
                      total: counts.total,
                      reused: reset ? 0 : counts.reused,
                      rebuilt: reset ? counts.total : counts.rebuilt,
                    })}
                  </p>
                )}
                {showStatus && source.vector_status && !resetVectors && (
                  <p className="font-medium text-foreground">
                    {t(`vectorStatus.${vectorStatusKey}`, {
                      reuseCount: source.vector_reuse_roles?.length ?? 0,
                      totalCount: (source.vector_reuse_roles?.length ?? 0) + (source.vector_rebuild_roles?.length ?? 0),
                    })}
                  </p>
                )}
                {source.image_index && (
                  <ImageIndexSummary
                    images={source.image_index}
                    reset={Boolean(resetVectors)}
                    status={status}
                  />
                )}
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
  onImported,
  onLegacyImport,
}: {
  open: boolean;
  onOpenChange: (open: boolean) => void;
  onImported: () => void;
  onLegacyImport: (file: File) => void | Promise<void>;
}) {
  const t = useTranslations("KnowledgeBundle");
  const locale = useLocale();
  const inputRef = React.useRef<HTMLInputElement>(null);
  const completionNotified = React.useRef<string | null>(null);
  const selectionRef = React.useRef(0);
  const invalidateSelection = React.useCallback(() => { selectionRef.current++; }, []);
  const [file, setFile] = React.useState<File | null>(null);
  const [transfer, setTransfer] = React.useState<KnowledgeBundleTransfer | null>(null);
  const [uploading, setUploading] = React.useState(false);
  const [deciding, setDeciding] = React.useState(false);
  const [dragActive, setDragActive] = React.useState(false);
  const [action, setAction] = React.useState<KnowledgeBundleImportDecision["action"]>("create_new");
  const [targets, setTargets] = React.useState(new Map<string, string | null>());
  const [resetVectors, setResetVectors] = React.useState(false);
  const [resume, setResume] = React.useState(true);
  const [error, setError] = React.useState<unknown | null>(null);

  React.useEffect(() => {
    if (open) return invalidateSelection;
    setFile(null);
    setTransfer(null);
    setUploading(false);
    setDeciding(false);
    setDragActive(false);
    setAction("create_new");
    setResetVectors(false);
    setError(null);
    completionNotified.current = null;
  }, [open, invalidateSelection]);

  const reportImportError = React.useCallback((reason: unknown | null) => {
    const restart = reason instanceof ApiError ? reuploadMessage(reason.code) : undefined;
    if (restart) {
      setTransfer(null);
      setFile(null);
      setError(new Error(t(restart)));
      return;
    }
    setError(reason);
  }, [t]);
  useKnowledgeBundleTransferPolling({
    open,
    transfer,
    onTransfer: setTransfer,
    onError: reportImportError,
  });

  const status = transfer ? normalizedKnowledgeBundleStatus(transfer.status) : null;
  const pending = status ? isKnowledgeBundleTransferPending(status) : false;
  const ready = status === "READY";
  const failed = status === "FAILED";
  const progress = knowledgeBundleProgressPercent(transfer?.progress ?? 0);
  const conflicts = transfer?.conflicts ?? [];
  const needsTargets = conflicts.some((conflict) => conflict.target_candidates?.length);
  const resolved = conflicts.map((conflict) => conflict.target_source_id
    || (conflict.target_candidates?.length && conflict.bundle_source_id
      ? targets.get(conflict.bundle_source_id)
      : undefined));
  const overwriteIds = resolved.filter((id): id is string => Boolean(id));
  const canOverwrite = Boolean(transfer?.allowed_actions.includes("update"))
    && resolved.every((id) => id !== undefined)
    && overwriteIds.length > 0
    && new Set(overwriteIds).size === overwriteIds.length;
  const decisionRequired = status === "DECISION_REQUIRED";
  const detail = transfer?.progress_detail;
  const offer = decisionRequired ? detail?.resume : undefined;
  const sameAction = offer?.action === (action === "overwrite" ? "update" : "new");
  const sameTargets = Object.entries(offer?.target_source_ids ?? {}).every(
    ([origin, target]) => targets.get(origin) === target,
  );
  const canResume = sameAction && sameTargets && resetVectors === offer?.reset_vectors;
  const continuing = canResume && resume;
  const vectorResetOffered = decisionRequired && (transfer?.sources ?? []).some(
    (source) => ["missing", "incompatible", "partial"].includes(source.vector_status ?? "")
      || (source.image_index?.status === "enabled" && source.vector_status !== "disabled"),
  );

  React.useEffect(() => {
    setAction("create_new");
    setTargets(new Map());
    setResetVectors(false);
    setResume(true);
  }, [transfer?.id]);

  React.useEffect(() => {
    if (!open || !transfer || !ready || completionNotified.current === transfer.id) return;
    completionNotified.current = transfer.id;
    notifySourceProvisioned();
    onImported();
  }, [onImported, open, ready, transfer]);

  const startFile = async (nextFile: File) => {
    const selection = ++selectionRef.current;
    setFile(null);
    setTransfer(null);
    setDeciding(false);
    setUploading(false);
    setError(null);
    if (!isSupportedKnowledgeBundleFile(nextFile)) {
      setError(new Error(t("invalidFile")));
      return;
    }
    if (isLegacyKnowledgeBundleFile(nextFile)) {
      await onLegacyImport(nextFile);
      if (selection === selectionRef.current) onOpenChange(false);
      return;
    }

    setFile(nextFile);
    setUploading(true);
    completionNotified.current = null;
    try {
      const next = await api.uploadKnowledgeBundle(nextFile);
      if (selection === selectionRef.current) setTransfer(next);
    } catch (reason) {
      if (selection === selectionRef.current) reportImportError(reason);
    } finally {
      if (selection === selectionRef.current) setUploading(false);
    }
  };

  const decide = async () => {
    if (!transfer || !file || !decisionRequired || deciding || (action === "overwrite" && !canOverwrite)) return;
    const selection = selectionRef.current;
    setDeciding(true);
    setError(null);
    try {
      const next = await api.decideKnowledgeBundleImport(transfer.id, {
        action,
        ...(action === "overwrite" && needsTargets ? { target_source_ids: Object.fromEntries(targets) } : {}),
        ...(vectorResetOffered && resetVectors ? { reset_vectors: true } : {}),
        ...(offer && !continuing ? { resume: false } : {}),
      });
      if (selection === selectionRef.current) setTransfer(next);
    } catch (reason) {
      if (selection === selectionRef.current) reportImportError(reason);
    } finally {
      if (selection === selectionRef.current) setDeciding(false);
    }
  };

  const chooseAnother = () => {
    invalidateSelection();
    setFile(null);
    setTransfer(null);
    setError(null);
    setAction("create_new");
    setResetVectors(false);
    completionNotified.current = null;
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="flex max-h-[calc(100svh-2rem)] max-w-2xl flex-col gap-0 overflow-hidden p-0">
        <DialogHeader className="shrink-0 flex-row items-center gap-3 border-b px-6 py-5 pr-12">
          <div className="grid size-10 shrink-0 place-items-center rounded-lg border bg-muted/50">
            <PackageOpen className="size-5" aria-hidden="true" />
          </div>
          <div className="space-y-1">
            <DialogTitle>{t("importTitle")}</DialogTitle>
            <DialogDescription className={file ? "sr-only" : "leading-6"}>{t("importDescription")}</DialogDescription>
          </div>
        </DialogHeader>

        <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto px-6 py-5 [&>*]:shrink-0">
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

          {offer && (
            <section className="rounded-lg border border-primary/20 bg-primary/[0.035] p-4">
              <div className="flex items-center gap-2">
                <Checkbox
                  id="knowledge-bundle-resume"
                  checked={continuing}
                  disabled={!canResume || deciding}
                  onCheckedChange={(checked) => setResume(checked === true)}
                />
                <label htmlFor="knowledge-bundle-resume" className="flex-1 cursor-pointer text-sm font-medium">
                  {t("resumeSaved")}
                </label>
                <span className="text-xs tabular-nums text-muted-foreground">
                  {t("previousProgress", { progress: knowledgeBundleProgressPercent(offer.progress) })}
                </span>
              </div>
              <SavedSegments detail={offer} />
              <p className="mt-2 text-xs leading-5 text-muted-foreground">
                {!sameAction
                  ? t("resumeAction", { action: offer.action === "new" ? t("createNew") : t("overwrite") })
                  : !sameTargets ? t("resumeTargets")
                    : !canResume ? t(offer.reset_vectors ? "resumeWithReset" : "resumeWithoutReset")
                      : continuing ? t("resumeHint") : t("restartHint")}
              </p>
            </section>
          )}

          {transfer && !offer && (
            <section
              className={cn(
                "rounded-lg border p-4",
                failed ? "border-destructive/35 bg-destructive/5 dark:bg-destructive/10" : "bg-muted/20",
              )}
              aria-labelledby="knowledge-bundle-import-progress"
            >
              <div className="mb-2 flex flex-wrap items-center gap-x-2 gap-y-1 text-sm">
                {(pending || uploading) && <Spinner className="size-4" />}
                {ready && <CheckCircle2 className="size-4 text-emerald-600" aria-hidden="true" />}
                <span
                  id="knowledge-bundle-import-progress"
                  role={failed ? "alert" : undefined}
                  className={cn(
                    "flex min-w-0 flex-1 items-center gap-2",
                    failed ? "font-semibold text-red-700 dark:text-red-400" : "font-medium",
                  )}
                >
                  {failed && <CircleX className="size-4 shrink-0" aria-hidden="true" />}
                  {status === "IMPORTING" && detail?.phase === "building_plan" ? t("buildingPlan")
                    : status ? t(`status.${status}`) : null}
                </span>
                {pending && detail?.resumed && (
                  <span className="order-last w-full text-xs text-muted-foreground sm:order-none sm:w-auto">
                    {t("resumed")}
                  </span>
                )}
                <span className="text-xs tabular-nums text-muted-foreground">{t("overallProgress", { progress })}</span>
              </div>
              <Progress
                className={failed ? "bg-destructive/15 [&>div]:bg-destructive" : undefined}
                value={progress}
                aria-valuenow={progress}
                aria-label={t("importProgress")}
              />
              {detail && <SavedSegments detail={detail} />}
              {failed && transfer && <ImportFailure transfer={transfer} />}
              {ready && <p className="mt-2 text-xs text-emerald-700 dark:text-emerald-400">{t("importComplete")}</p>}
            </section>
          )}

          {transfer && (
            <KnowledgeBundleImportSummary
              transfer={transfer}
              resetVectors={decisionRequired ? resetVectors : transfer.reset_vectors}
            />
          )}

          {transfer && conflicts.length > 0 && (
            <div className="rounded-lg border border-amber-500/30 bg-amber-500/5 p-4">
              <p className="flex items-center gap-2 text-sm font-medium text-amber-800 dark:text-amber-300">
                <TriangleAlert className="size-4" aria-hidden="true" />
                {t("conflictTitle", { count: conflicts.length })}
              </p>
              <p className="mt-1.5 text-xs leading-5 text-muted-foreground">
                {needsTargets && decisionRequired
                  ? t("chooseConflictTargets")
                  : t("conflictDescription", { count: overwriteIds.length })}
              </p>
              <ul
                aria-label={t("conflictTitle", { count: conflicts.length })}
                className="mt-2 space-y-1"
              >
                {conflicts.map((conflict) => {
                  const bundleLabel = conflict.source_name || conflict.bundle_source_id || "";
                  const targetLabel = conflict.target_source_name || conflict.target_source_id || "";
                  const key = conflict.bundle_source_id
                    ?? conflict.target_source_id
                    ?? conflict.source_name;
                  const origin = conflict.bundle_source_id;
                  if (decisionRequired && origin && conflict.target_candidates?.length) {
                    const selected = targets.get(origin);
                    const previous = offer?.target_source_ids?.[origin];
                    return (
                      <li key={origin} className="text-xs leading-5">
                        <label className="grid gap-1 break-all">
                          {bundleLabel} ({origin})
                          <select
                            disabled={deciding || !transfer.allowed_actions.includes("update")}
                            className="min-w-0 max-w-full rounded-md border bg-background px-2 py-1"
                            value={selected === null ? "new" : selected ? `target:${selected}` : ""}
                            onChange={(event) => {
                              const value = event.currentTarget.value;
                              const target = value === "new" ? null : value.slice("target:".length);
                              setTargets((previous) => new Map(previous).set(origin, target));
                              setAction("create_new");
                            }}
                          >
                            <option value="" disabled>{t("chooseConflictTarget")}</option>
                            <option value="new">{t("createNew")}{previous === null && t("previousTarget")}</option>
                            {conflict.target_candidates.map(({ id, name }) => (
                              <option key={id} value={`target:${id}`} disabled={id !== selected && overwriteIds.includes(id)}>
                                {name} ({id}){previous === id && t("previousTarget")}
                              </option>
                            ))}
                          </select>
                        </label>
                      </li>
                    );
                  }
                  return (
                    <li key={key} className="break-words text-xs leading-5">
                      {bundleLabel} → {targetLabel || t("createNew")}
                    </li>
                  );
                })}
              </ul>
            </div>
          )}

          {transfer && vectorResetOffered && (
            <section
              className="rounded-lg border border-amber-500/30 bg-amber-500/5 p-4"
              aria-labelledby="knowledge-bundle-vector-reset-title"
            >
              <p
                id="knowledge-bundle-vector-reset-title"
                className="flex items-center gap-2 text-sm font-medium text-amber-800 dark:text-amber-300"
              >
                <TriangleAlert className="size-4" aria-hidden="true" />
                {t("vectorResetTitle")}
              </p>
              <p className="mt-1.5 text-xs leading-5 text-muted-foreground">
                {t("vectorResetDescription")}
              </p>
              <div className="mt-3 flex items-start gap-3 rounded-md border bg-background/60 p-3">
                <Checkbox
                  id="knowledge-bundle-reset-vectors"
                  name="reset_vectors"
                  checked={resetVectors}
                  disabled={deciding}
                  onCheckedChange={(checked) => setResetVectors(checked === true)}
                  aria-describedby="knowledge-bundle-reset-vectors-hint"
                  className="mt-0.5"
                />
                <label
                  htmlFor="knowledge-bundle-reset-vectors"
                  className="cursor-pointer text-xs leading-5 text-muted-foreground"
                >
                  <span className="block text-sm font-medium text-foreground">{t("resetVectors")}</span>
                  <span id="knowledge-bundle-reset-vectors-hint" className="mt-1 block">
                    {t("resetVectorsHint")}
                  </span>
                </label>
              </div>
            </section>
          )}

          {decisionRequired && conflicts.length > 0 && (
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
                canOverwrite ? "cursor-pointer" : "opacity-50",
              )}>
                <input
                  type="radio"
                  name="knowledge-bundle-import-action"
                  value="overwrite"
                  checked={action === "overwrite"}
                  disabled={!canOverwrite}
                  onChange={() => setAction("overwrite")}
                  className="mt-1"
                />
                <span>
                  <span className="block text-sm font-medium">{t("overwrite")}</span>
                  <span className="mt-1 block text-xs leading-5 text-muted-foreground">
                    {t("overwriteHint", { count: overwriteIds.length })}
                  </span>
                </span>
              </label>
            </fieldset>
          )}

          {(failed || (!file && !transfer && !uploading)) && (
            <FailedImports onDiscard={id => { if (id === transfer?.id) chooseAnother(); }} />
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
              disabled={deciding || (action === "overwrite" && !canOverwrite)}
            >
              {deciding && <Spinner />}
              {deciding ? t("deciding") : continuing
                ? t(action === "overwrite" ? "resumeOverwrite" : "resumeImport")
                : action === "overwrite" ? t("overwrite") : t("createNew")}
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
