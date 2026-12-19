"use client";

import * as React from "react";
import { Download, FileScan, FileText, Pause, Play, RefreshCw, Trash2 } from "lucide-react";
import { useLocale, useTranslations } from "next-intl";
import { toast } from "sonner";

import { ApiError } from "@/lib/api";
import { getDiagnosticsStore } from "@/lib/diagnostics";
import { deriveDocumentActivity, type DocumentActivity } from "@/lib/document-activity";
import type { Doc } from "@/lib/types";
import { formatBytes, formatTokenCount, relativeTime } from "@/lib/format";
import { hasRecordedTokenUsage } from "@/lib/document-metadata";
import { documentParserStatus } from "@/lib/document-parser-status";
import { ModelNames } from "@/components/features/model-names";
import { useDetailPanel } from "@/components/features/detail-panel";
import { useApp } from "@/components/features/app-shell";
import { DocumentProcessingBadge, DocumentProcessingProgress } from "@/components/features/document-processing-progress";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { useOctxExports } from "@/components/features/octx-export-provider";
import type { DocumentControlAction } from "@/components/features/use-source-content";

function canReparse(document: Doc) {
  return document.status === "failed" && document.processing_stage === "image_indexing"
    && document.has_publication && document.original_file_available !== false;
}

export function DocumentList({
  sourceId,
  sourceName,
  documents,
  activities,
  onAction,
  variant = "normal",
  onOpenDocument,
}: {
  sourceId: string;
  sourceName: string;
  documents: Doc[];
  activities: Record<string, DocumentActivity>;
  onAction: (document: Doc, action: DocumentControlAction, confirmationToken?: string) => Promise<boolean>;
  variant?: "normal" | "compact";
  onOpenDocument?: (document: Doc) => void;
}) {
  const t = useTranslations("DocumentList");
  const locale = useLocale();
  const { open } = useDetailPanel();
  const { timezone } = useApp();
  const { startDocumentExport, isSourceExporting } = useOctxExports();
  const exportRunning = isSourceExporting(sourceId);
  const [restart, setRestart] = React.useState<{
    document: Doc; token: string; action: "reprocess" | "reparse"; changed: boolean;
  } | null>(null);

  React.useEffect(() => {
    if (!restart) return;
    const current = documents.find((doc) => doc.id === restart.document.id);
    if (restart.document.source_id !== sourceId || !current || (restart.action === "reparse" && !canReparse(current))) {
      setRestart(null);
    }
  }, [documents, restart, sourceId]);

  async function perform(document: Doc, action: DocumentControlAction, confirmationToken?: string): Promise<boolean> {
    const images = document.processing_stage === "image_indexing";
    try {
      const applied = await onAction(document, action, confirmationToken);
      if (!applied) return false;
      if (action === "reparse") toast.success(t("requeued"));
      else if (action === "reprocess") toast.success(t(images ? "resumed" : "requeued"));
      else if (action === "pause") toast.success(t(images ? "pausingImages" : "pausing"));
      else if (action === "resume") toast.success(t("resumed"));
      else toast.success(t("deleting"));
      getDiagnosticsStore().record("knowledge.upload", {
        action: `document.${action}`,
        source_id: sourceId,
        document_id: document.id,
        filename: document.filename,
        status: document.status,
        chunk_count: document.chunk_count,
        event_count: document.event_count,
      });
      return true;
    } catch (error) {
      if (error instanceof ApiError && error.code === "document_restart_required") {
        const changed = error.restartReason === "confirmation_target_changed" || error.restartReason === "confirmation_expired";
        const original = error.restartReason === "image_reprocessing_requested";
        const canConfirm = action === "reparse" ? original || changed : !images && !original;
        if (error.confirmationToken && canConfirm) {
          setRestart({
            document, token: error.confirmationToken, changed,
            action: action === "reparse" ? "reparse" : "reprocess",
          });
          return false;
        }
        if (action === "reparse" && error.restartReason === "resume_input_unavailable") {
          setRestart(null);
          toast.error(t("originalUnavailable"));
          return false;
        }
      }
      if (action === "reparse") setRestart(null);
      const fallback =
        action === "delete"
          ? t("deleteFailed")
          : !images && action === "pause"
            ? t("pauseFailed")
            : !images && action === "resume"
              ? t("resumeFailed")
              : t("operationFailed");
      toast.error(error instanceof ApiError ? error.message : fallback);
      getDiagnosticsStore().record("error", {
        context: `document.${action}`,
        source_id: sourceId,
        document_id: document.id,
        filename: document.filename,
        error_message: error instanceof ApiError ? error.message : String(error),
      });
      return false;
    }
  }

  function openDocument(document: Doc) {
    if (document.status === "deleting" || document.status === "delete_failed") return;
    if (onOpenDocument) onOpenDocument(document);
    else open({ kind: "document", sourceId, documentId: document.id });
  }

  function actions(document: Doc, activity: DocumentActivity, compact = false) {
    const buttonClass = compact ? "size-7" : undefined;
    const images = document.processing_stage === "image_indexing";
    return (
      <div className="flex shrink-0 items-center gap-0.5">
        {document.has_publication && (
          <Button
            variant="ghost"
            size="icon"
            className={buttonClass}
            title={t("exportOctx")}
            disabled={exportRunning || document.status === "deleting" || document.status === "delete_failed" || activity.phase === "deleting"}
            onClick={() =>
              void startDocumentExport(
                sourceId,
                sourceName,
                document.id,
                document.filename,
              )
            }
          >
            <Download className="size-4" />
          </Button>
        )}
        {(document.status === "extracting" || (images && document.status === "pending")) && (
          <Button
            variant="ghost"
            size="icon"
            className={buttonClass}
            title={t(images ? "pauseImages" : "pause")}
            disabled={!activity.canPause}
            onClick={() => void perform(document, "pause")}
          >
            <Pause className="size-4" />
          </Button>
        )}
        {document.status === "paused" && (
          <Button
            variant="ghost"
            size="icon"
            className={buttonClass}
            title={t(images ? "resumeImages" : "resume")}
            disabled={activity.busy}
            onClick={() => void perform(document, "resume")}
          >
            <Play className="size-4" />
          </Button>
        )}
        {((document.status === "failed" && !images) || document.status === "ready") && (
          <Button
            variant="ghost"
            size="icon"
            className={buttonClass}
            title={t("reprocess")}
            disabled={activity.busy}
            onClick={() => void perform(document, "reprocess")}
          >
            <RefreshCw className={activity.busy ? "size-4 animate-spin" : "size-4"} />
          </Button>
        )}
        <Button
          variant="ghost"
          size="icon"
          className={`${buttonClass ?? ""} text-muted-foreground hover:text-destructive`}
          title={t(document.status === "deleting" || document.status === "delete_failed" ? "continueDelete" : "delete")}
          disabled={!activity.canDelete}
          onClick={() => void perform(document, "delete")}
        >
          <Trash2 className="size-4" />
        </Button>
      </div>
    );
  }

  function recoveryActions(document: Doc, activity: DocumentActivity, compact = false) {
    if (document.status !== "failed" || document.processing_stage !== "image_indexing") return null;
    return (
      <div className={`flex basis-full flex-wrap items-center gap-1 ${compact ? "pb-2" : "sm:pl-12"}`}>
        <Button
          variant="outline"
          size="sm"
          className="gap-1 px-2 text-xs"
          title={t("retryImages")}
          disabled={activity.busy}
          onClick={() => void perform(document, "reprocess")}
        >
          <RefreshCw />
          {t("retryImages")}
        </Button>
        {canReparse(document) && (
          <Button
            variant="ghost"
            size="sm"
            className="gap-1 px-2 text-xs text-muted-foreground"
            title={t("reparseOriginal")}
            disabled={activity.busy}
            onClick={() => void perform(document, "reparse")}
          >
            <FileScan />
            {t("reparseOriginal")}
          </Button>
        )}
      </div>
    );
  }

  const reparse = restart?.action === "reparse";
  const restartDialog = <ConfirmDialog
    open={restart !== null}
    onOpenChange={(opened) => { if (!opened) setRestart(null); }}
    title={t(reparse ? "reparseTitle" : "restartTitle")}
    description={reparse ? (
      <span className="[overflow-wrap:anywhere]">
        {restart.changed && <span className="mb-2 block font-medium">{t("reparseChanged")}</span>}
        {t("reparseDescription", { filename: restart.document.filename })}
      </span>
    ) : t(restart?.changed ? "restartChangedDescription" : "restartDescription")}
    confirmLabel={t(reparse ? "reparseOriginal" : "restartConfirm")}
    onConfirm={() => restart ? perform(restart.document, restart.action, restart.token) : false}
    destructive={reparse}
  />;

  if (variant === "compact") {
    return (
      <>
      {restartDialog}
      <div className="space-y-0.5">
        {documents.map((document) => {
          const activity = activities[document.id] ?? deriveDocumentActivity(document);
          const parser = documentParserStatus(document);
          return (
            <div
              key={document.id}
              className="group/document flex flex-wrap items-center gap-1 rounded-lg px-1 transition-colors hover:bg-muted"
            >
              <button
                type="button"
                onClick={() => openDocument(document)}
                disabled={document.status === "deleting" || document.status === "delete_failed"}
                className="flex min-w-0 flex-1 items-center gap-3 rounded-lg px-1.5 py-2.5 text-left outline-none focus-visible:ring-2 focus-visible:ring-ring"
                title={t("viewDocument")}
              >
                <div className="grid size-9 shrink-0 place-items-center rounded-lg bg-muted text-muted-foreground transition-colors group-hover/document:text-foreground">
                  <FileText className="size-4" />
                </div>
                <div className="min-w-0 flex-1">
                  <div className="truncate text-sm font-medium text-foreground">
                    {document.filename}
                  </div>
                  <div className="mt-0.5 flex min-w-0 flex-wrap items-center gap-x-1.5 text-[11px] text-muted-foreground">
                    <span>{formatBytes(document.size_bytes, locale)}</span>
                    <span>·</span>
                    <span>{relativeTime(document.created_at, timezone, locale)}</span>
                    {hasRecordedTokenUsage(document.token_usage) && (
                      <>
                        <span>·</span>
                        <span>{t("tokens", { count: formatTokenCount(document.token_usage, locale) })}</span>
                      </>
                    )}
                  </div>
                  <ModelNames extraction={document.extraction_model?.model} embedding={document.embedding_model} className="mt-0.5" />
                  {parser && (
                    <div
                      className="mt-0.5 truncate text-[11px] text-muted-foreground"
                      title={t(`parser.${parser.methodKey}`)}
                    >
                      {t(`parser.${parser.methodKey}`)}
                      {parser.progressKey ? ` · ${t(`parser.${parser.progressKey}`)}` : ""}
                    </div>
                  )}
                  {activity.error && (
                    <p className="mt-0.5 truncate text-[11px] text-destructive" title={activity.error}>
                      {activity.error}
                    </p>
                  )}
                  <DocumentProcessingProgress document={document} activity={activity} compact />
                </div>
                <DocumentProcessingBadge document={document} activity={activity} />
              </button>
              {actions(document, activity, true)}
              {recoveryActions(document, activity, true)}
            </div>
          );
        })}
      </div>
      </>
    );
  }

  return (
    <>
    {restartDialog}
    <div className="overflow-hidden rounded-lg border bg-card">
      {documents.map((document, index) => {
        const activity = activities[document.id] ?? deriveDocumentActivity(document);
        const parser = documentParserStatus(document);
        return (
          <div
            key={document.id}
            className={
              "flex flex-wrap items-center gap-3 px-4 py-3 transition-colors hover:bg-muted/60 max-sm:justify-end max-sm:gap-y-2 "
              + (index > 0 ? "border-t" : "")
            }
          >
            <div className="hidden size-9 shrink-0 place-items-center rounded-md bg-muted text-muted-foreground sm:grid">
              <FileText className="size-4" />
            </div>
            <button
              type="button"
              onClick={() => openDocument(document)}
              disabled={document.status === "deleting" || document.status === "delete_failed"}
              className="min-w-0 rounded-md text-left outline-none focus-visible:bg-muted/60 max-sm:w-full sm:flex-1"
              title={t("viewDetails")}
            >
              <div className="truncate text-sm font-medium text-foreground">
                {document.filename}
              </div>
              <div className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-muted-foreground">
                <span>{formatBytes(document.size_bytes, locale)}</span>
                <span>·</span>
                <span>{relativeTime(document.created_at, timezone, locale)}</span>
                {document.has_publication && (
                  <>
                    <span>·</span>
                    <span>
                      {t("chunksAndEvents", {
                        chunks: document.chunk_count,
                        events: document.event_count,
                      })}
                    </span>
                  </>
                )}
                {hasRecordedTokenUsage(document.token_usage) && (
                  <><span>·</span><span>{t("tokens", { count: formatTokenCount(document.token_usage, locale) })}</span></>
                )}
                {activity.error && (
                  <>
                    <span>·</span>
                    <span className="text-destructive max-sm:line-clamp-2 max-sm:[overflow-wrap:anywhere] sm:truncate" title={activity.error}>
                      {activity.error}
                    </span>
                  </>
                )}
              </div>
              <ModelNames extraction={document.extraction_model?.model} embedding={document.embedding_model} className="mt-0.5" />
              {parser && (
                <div
                  className="mt-0.5 truncate text-xs text-muted-foreground"
                  title={t(`parser.${parser.methodKey}`)}
                >
                  {t(`parser.${parser.methodKey}`)}
                  {parser.progressKey ? ` · ${t(`parser.${parser.progressKey}`)}` : ""}
                </div>
              )}
              <DocumentProcessingProgress document={document} activity={activity} />
            </button>
            <DocumentProcessingBadge document={document} activity={activity} />
            {actions(document, activity)}
            {recoveryActions(document, activity)}
          </div>
        );
      })}
    </div>
    </>
  );
}
