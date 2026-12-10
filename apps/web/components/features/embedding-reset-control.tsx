"use client";

import * as React from "react";
import { RotateCcw } from "lucide-react";
import { useTranslations } from "next-intl";

import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Progress } from "@/components/ui/progress";
import { Spinner } from "@/components/ui/spinner";
import { api } from "@/lib/api";
import type { EmbeddingResetDraft, EmbeddingResetJob, EmbeddingResetPreview } from "@/lib/types";

function isActive(job: EmbeddingResetJob | null) {
  return job?.status === "queued" || job?.status === "running" || job?.status === "paused";
}

function runningStageKey(stage: string) {
  if (stage === "waiting") return "resetWaiting";
  if (stage === "verifying") return "resetVerifying";
  if (stage === "publishing") return "resetPublishing";
  if (stage === "preparing") return "resetPreparing";
  return "resetBuilding";
}

function stageKey(job: EmbeddingResetJob) {
  if (job.status === "succeeded") {
    return (job.image_failures?.length ?? 0) > 0 ? "resetCompleteWithImageFailures" : "resetComplete";
  }
  if (job.status === "failed") return "resetFailed";
  if (job.status === "paused") return "resetPaused";
  if (job.status === "queued") return "resetQueued";
  return runningStageKey(job.stage);
}

export function EmbeddingResetControl({ disabled, enableHint, readDraft, onBusy, onPublished }: {
  disabled: boolean;
  enableHint?: string;
  readDraft: () => EmbeddingResetDraft | null;
  onBusy: (busy: boolean) => void;
  onPublished: () => Promise<void>;
}) {
  const t = useTranslations("ModelConfig");
  const [job, setJob] = React.useState<EmbeddingResetJob | null>(null);
  const [preview, setPreview] = React.useState<{ draft: EmbeddingResetDraft; result: EmbeddingResetPreview } | null>(null);
  const [testing, setTesting] = React.useState(false);
  const [error, setError] = React.useState("");
  const [readError, setReadError] = React.useState(false);
  const [loaded, setLoaded] = React.useState(false);
  const [refresh, setRefresh] = React.useState(0);
  const previous = React.useRef<EmbeddingResetJob | null | undefined>(undefined);
  const hiddenId = React.useRef<string | null>(null);
  const revision = React.useRef(0);
  const busy = testing || preview !== null || isActive(job);
  React.useEffect(() => { onBusy(busy); }, [busy, onBusy]);

  React.useEffect(() => {
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    let reading = false;
    const poll = async () => {
      if (reading) return;
      reading = true;
      clearTimeout(timer);
      const currentRevision = revision.current;
      try {
        const latest = await api.getEmbeddingReset(controller.signal);
        if (controller.signal.aborted || currentRevision !== revision.current) return;
        const prior = previous.current;
        previous.current = latest;
        if (prior === undefined && latest && !isActive(latest)) {
          hiddenId.current = latest.id;
        } else if (isActive(latest)) {
          hiddenId.current = null;
        }
        setJob(latest && latest.id !== hiddenId.current ? latest : null);
        setLoaded(true);
        setReadError(false);
        if (isActive(latest)) timer = setTimeout(poll, 1500);
        if (latest?.status === "succeeded" && prior !== undefined &&
            (prior?.id !== latest.id || prior.status !== "succeeded")) {
          await onPublished();
        }
      } catch {
        if (controller.signal.aborted || currentRevision !== revision.current) return;
        setReadError(true);
        timer = setTimeout(poll, 5000);
      } finally {
        reading = false;
      }
    };
    void poll();
    window.addEventListener("focus", poll);
    return () => {
      controller.abort();
      clearTimeout(timer);
      window.removeEventListener("focus", poll);
    };
  }, [refresh, onPublished]);

  async function preflight() {
    if (busy || disabled || !loaded) return;
    const draft = readDraft();
    if (!draft) return;
    setTesting(true);
    setError("");
    try {
      const result = await api.previewEmbeddingReset(draft);
      setPreview({ draft, result });
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : t("resetPreviewFailed"));
      setRefresh(value => value + 1);
    } finally {
      setTesting(false);
    }
  }

  async function confirm() {
    if (!preview) return false;
    try {
      const accepted = await api.startEmbeddingReset(preview.draft, preview.result.confirmation_token);
      hiddenId.current = null;
      revision.current += 1;
      previous.current = accepted;
      setJob(accepted);
      if (accepted.status === "succeeded") await onPublished();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : t("resetStartFailed"));
    } finally {
      setPreview(null);
      setRefresh(value => value + 1);
    }
    return true;
  }

  const percent = job && job.total_vectors > 0 && job.status !== "queued"
    && job.stage !== "waiting" && job.stage !== "preparing"
    ? Math.max(0, Math.min(100, Math.round(job.completed_vectors * 100 / job.total_vectors))) : null;
  return (
    <div className="space-y-3 border-t pt-3">
      <div className="flex flex-wrap items-center justify-end gap-2">
        {enableHint && !busy && <p className="mr-auto text-sm text-muted-foreground">{enableHint}</p>}
        <Button type="button" variant="destructive" onClick={preflight} disabled={busy || disabled || !loaded}>
          {testing ? <Spinner /> : <RotateCcw />}
          {testing ? t("resetTesting") : t("resetAll")}
        </Button>
      </div>
      {error && <p role="alert" className="break-words text-sm text-destructive">{error}</p>}
      {readError && <div role="alert" className="flex items-center gap-2 text-sm">
        {t("resetReadFailed")}
        <Button type="button" variant="outline" size="sm" onClick={() => setRefresh(value => value + 1)}>{t("resetRefresh")}</Button>
      </div>}
      {job && <div role="status" className="space-y-2 rounded-md border p-3 text-sm">
        <div className="flex flex-wrap justify-between gap-1">
          <strong>{t(stageKey(job))}</strong>
          <span>{t("resetTarget", { model: job.target.model, dimensions: job.target.dimensions })}</span>
        </div>
        {percent !== null && <>
          <Progress value={percent} aria-label={t("resetVectorProgress")} aria-valuenow={percent} />
          <p className="text-muted-foreground">{t("resetCounts", { completed: job.completed_vectors, total: job.total_vectors, percent })}</p>
        </>}
        {job.current_source && <p className="break-words">{t("resetCurrentSource", { source: job.current_source })}</p>}
        {job.status === "failed" && job.failed_stage &&
          <p>{t("resetFailedStage", { stage: t(runningStageKey(job.failed_stage)) })}</p>}
        {job.error && <p className="break-words text-destructive">{job.error}</p>}
        {job.status === "failed" && <p>{t("resetRetryHint")}</p>}
        {job.status === "succeeded" && (job.image_failures?.length ?? 0) > 0 && <>
          <p role="alert">{t("resetImageFailures", { count: job.image_failures.length })}</p>
          <p>{t("resetImageRetryHint")}</p>
        </>}
      </div>}
      <ConfirmDialog
        open={preview !== null}
        onOpenChange={open => { if (!open) setPreview(null); }}
        title={t("resetQuestion")}
        description={preview && <span className="block space-y-3 text-left">
          <span className="block">{t("resetWarning", {
            sources: preview.result.source_count, documents: preview.result.document_count,
          })}</span>
          <span className="block">
            <strong className="block">{t("resetPriorModels")}</strong>
            <span className="block max-h-[20dvh] overflow-y-auto break-words">
              {preview.result.distribution.length ? preview.result.distribution.map(row =>
                <span key={JSON.stringify([row.provider, row.model, row.dimensions])} className="block">
                  {t("resetPrevious", { model: row.model ?? t("resetUnknownModel"),
                    dimensions: row.dimensions ?? t("resetUnknownDimensions"), count: row.document_count })}
                  {row.provider && ` · ${row.provider}`}
                </span>) : t("resetNoDocuments")}
            </span>
          </span>
          <strong className="block break-words text-foreground">{t("resetCheckedTarget", {
            model: preview.result.target.model, dimensions: preview.result.target.dimensions,
          })}</strong>
        </span>}
        confirmLabel={t("resetConfirm")}
        onConfirm={confirm}
      />
    </div>
  );
}
