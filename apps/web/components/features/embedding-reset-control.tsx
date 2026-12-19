"use client";

import * as React from "react";
import { RotateCcw } from "lucide-react";
import { useTranslations } from "next-intl";

import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Progress } from "@/components/ui/progress";
import { Spinner } from "@/components/ui/spinner";
import { api } from "@/lib/api";
import type { EmbeddingResetDraft, EmbeddingResetJob, EmbeddingResetPreview, EmbeddingResetScope } from "@/lib/types";

function isActive(job: EmbeddingResetJob | null) {
  return job?.status === "queued" || job?.status === "running" || job?.status === "paused";
}

function runningStageKey(stage: string) {
  if (stage === "waiting") return "resetWaiting";
  if (stage === "verifying") return "resetVerifying";
  if (stage === "publishing") return "resetPublishing";
  if (stage === "preparing") return "resetPreparing";
  if (stage === "scanning") return "resetScanning";
  if (stage === "images") return "resetImages";
  return "resetBuilding";
}

function hasImageFailures(result: EmbeddingResetJob | EmbeddingResetPreview) {
  return Boolean(result.image_failed || result.image_failures?.length);
}

function stageKey(job: EmbeddingResetJob) {
  if (job.status === "succeeded") {
    return hasImageFailures(job) ? "resetCompleteWithImageFailures" : "resetComplete";
  }
  if (job.status === "failed") return "resetFailed";
  if (job.status === "paused") return "resetPaused";
  if (job.status === "queued") return "resetQueued";
  return runningStageKey(job.stage);
}

function ImageFailures({ result }: { result: EmbeddingResetPreview | EmbeddingResetJob }) {
  const t = useTranslations("ModelConfig");
  if (!hasImageFailures(result)) return null;
  const failed = result.image_failed ?? 0;
  const failures = result.image_failures ?? [];
  return <span className="block space-y-1">
    <strong role="alert" className="flex flex-wrap gap-x-2 text-destructive">
      {failed > 0 && <span>{t("resetFailedImages", { count: failed })}</span>}
      {failures.length > 0 && <span>{t("resetImageFailures", { count: failures.length })}</span>}
    </strong>
    {failures.length > 0 && <span className="block max-h-[14dvh] overflow-y-auto break-words">
      {failures.map(failure => (
        <span key={JSON.stringify([failure.source_id, failure.document_id])} className="block">
          {failure.filename} · {failure.error_type}
        </span>
      ))}
    </span>}
    <span className="block">{t("resetImageRetryHint")}</span>
  </span>;
}

function ImagePreview({ result }: { result: EmbeddingResetPreview }) {
  const t = useTranslations("ModelConfig");
  if (result.scope !== "images_only" && !result.image_references && !result.image_total && !hasImageFailures(result)) {
    return null;
  }
  return <span className="block space-y-1">
    <span className="block">{t("resetImageSummary", {
      references: result.image_references ?? 0, filtered: result.image_filtered ?? 0, total: result.image_total ?? 0,
    })}</span>
    <strong className="block">{t("resetImagePlan", {
      reused: result.image_reused ?? 0, pending: result.image_pending ?? 0,
    })}</strong>
    <ImageFailures result={result} />
  </span>;
}

function ResetProgress({ job }: { job: EmbeddingResetJob }) {
  const t = useTranslations("ModelConfig");
  if (job.status === "queued" || job.stage === "waiting" || job.stage === "preparing") return null;
  const images = job.scope === "images_only" || job.stage === "images" || job.failed_stage === "images" ||
    (job.status === "succeeded" && Boolean(job.image_total));
  const completed = images ? (job.image_indexed ?? 0) + (job.image_reused ?? 0) : job.completed_vectors;
  const total = images ? job.image_total ?? 0 : job.total_vectors;
  const percent = total > 0 && job.stage !== "scanning"
    ? Math.max(0, Math.min(completed < total ? 99 : 100, Math.round(completed * 100 / total))) : null;
  return <>
    {percent !== null && <>
      <Progress value={percent} aria-label={t(images ? "resetImageProgress" : "resetVectorProgress")} aria-valuenow={percent} />
      <p className="text-muted-foreground">
        {images ? t("resetImageCounts", { completed, total, percent, indexed: job.image_indexed ?? 0,
          reused: job.image_reused ?? 0 }) : t("resetCounts", { completed, total, percent })}
      </p>
    </>}
    {(images || job.stage === "scanning") && job.completed_documents != null &&
      <p>{t("resetDocuments", { completed: job.completed_documents, total: job.document_count })}</p>}
  </>;
}

export function EmbeddingResetControl({ disabled, enableHint, allowImagesOnly, draft, onBusy, onPublished }: {
  disabled: boolean;
  enableHint?: string;
  allowImagesOnly: boolean;
  draft: EmbeddingResetDraft;
  onBusy: (busy: boolean) => void;
  onPublished: () => Promise<void>;
}) {
  const t = useTranslations("ModelConfig");
  const [job, setJob] = React.useState<EmbeddingResetJob | null>(null);
  const [preview, setPreview] = React.useState<{ draft: EmbeddingResetDraft; result: EmbeddingResetPreview } | null>(null);
  const [selection, setSelection] = React.useState<EmbeddingResetScope>("images_only");
  const scope = allowImagesOnly ? selection : "all";
  const nothingPending = preview?.result.scope === "images_only" && preview.result.image_pending === 0;
  const [testing, setTesting] = React.useState(false);
  const [error, setError] = React.useState("");
  const [readError, setReadError] = React.useState(false);
  const [loaded, setLoaded] = React.useState(false);
  const [refresh, setRefresh] = React.useState(0);
  const previous = React.useRef<EmbeddingResetJob | null | undefined>(undefined);
  const hiddenId = React.useRef<string | null>(null);
  const revision = React.useRef(0);
  const busy = testing || (preview !== null && !nothingPending) || isActive(job);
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
        if (prior === undefined && latest && !isActive(latest) && !hasImageFailures(latest)) {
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
          setSelection("images_only");
          setPreview(null);
          if (latest.scope !== "images_only") await onPublished();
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
    const target = scope === "images_only" ? {} : draft;
    setTesting(true);
    setError("");
    setPreview(null);
    try {
      const result = await api.previewEmbeddingReset(target, scope);
      if ((result.scope ?? "all") !== scope || (scope === "images_only" && result.image_pending == null)) {
        setError(t("resetScopeMismatch"));
        return;
      }
      setPreview({ draft: target, result });
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : t("resetPreviewFailed"));
      setRefresh(value => value + 1);
    } finally {
      setTesting(false);
    }
  }

  async function confirm() {
    if (!preview || nothingPending) return false;
    try {
      const accepted = await api.startEmbeddingReset(preview.draft, preview.result.confirmation_token,
        preview.result.scope ?? "all");
      hiddenId.current = null;
      revision.current += 1;
      previous.current = accepted;
      setJob(accepted);
      if (accepted.status === "succeeded") {
        setSelection("images_only");
        if (accepted.scope !== "images_only") await onPublished();
      }
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : t("resetStartFailed"));
    } finally {
      setPreview(null);
      setRefresh(value => value + 1);
    }
    return true;
  }

  const imagesOnly = preview?.result.scope === "images_only";
  const showSummary = nothingPending && scope === "images_only" && !isActive(job);
  return (
    <div className="space-y-3 border-t pt-3">
      <div className="flex flex-wrap items-center justify-end gap-2">
        {allowImagesOnly && <fieldset disabled={busy || disabled || !loaded}
          className="mr-auto flex min-w-0 flex-wrap gap-x-4 gap-y-1 text-sm">
          <legend className="sr-only">{t("resetScope")}</legend>
          {(["images_only", "all"] as const).map(value => (
            <label key={value} className="flex items-center gap-2">
              <input type="radio" name="embedding-reset-scope" value={value}
                checked={(isActive(job) ? job?.scope ?? "all" : selection) === value}
                onChange={() => { setSelection(value); setPreview(null); setError(""); }} />
              {t(value === "images_only" ? "resetImagesOnly" : "resetFull")}
            </label>
          ))}
        </fieldset>}
        {enableHint && !busy && <p className="mr-auto text-sm text-muted-foreground">{enableHint}</p>}
        <Button type="button" variant="outline" onClick={preflight} disabled={busy || disabled || !loaded}>
          {testing ? <Spinner /> : <RotateCcw />}
          {testing ? t(scope === "images_only" ? "resetScanning" : "resetTesting") : t("resetAll")}
        </Button>
      </div>
      {error && <p role="alert" className="break-words text-sm text-destructive">{error}</p>}
      {readError && <div role="alert" className="flex items-center gap-2 text-sm">
        {t("resetReadFailed")}
        <Button type="button" variant="outline" size="sm" onClick={() => setRefresh(value => value + 1)}>{t("resetRefresh")}</Button>
      </div>}
      {showSummary && <div role="status" className="space-y-2 rounded-md border p-3 text-sm">
        <strong>{t("resetNothingPending")}</strong>
        <ImagePreview result={preview.result} />
      </div>}
      {job && !showSummary && <div role="status" className="space-y-2 rounded-md border p-3 text-sm">
        <div className="flex flex-wrap justify-between gap-1">
          <strong>{t(stageKey(job))}</strong>
          <span>{t("resetTarget", { model: job.target.model, dimensions: job.target.dimensions })}</span>
        </div>
        <ResetProgress job={job} />
        {job.current_source && <p className="break-words">{t("resetCurrentSource", { source: job.current_source })}</p>}
        {job.status === "failed" && job.failed_stage &&
          <p>{t("resetFailedStage", { stage: t(runningStageKey(job.failed_stage)) })}</p>}
        {job.error && <p className="break-words text-destructive">{job.error}</p>}
        {job.status === "failed" && !hasImageFailures(job) && <p>{t("resetRetryHint")}</p>}
        {!isActive(job) && <ImageFailures result={job} />}
      </div>}
      <ConfirmDialog
        open={preview !== null && !nothingPending}
        onOpenChange={open => { if (!open) setPreview(null); }}
        title={t(imagesOnly ? "resetImageQuestion" : "resetQuestion")}
        description={preview && <span className="block max-h-[55dvh] space-y-3 overflow-y-auto text-left">
          <span className="block">{t(imagesOnly ? "resetImageWarning" : "resetWarning", {
            sources: preview.result.source_count, documents: preview.result.document_count,
          })}</span>
          <ImagePreview result={preview.result} />
          {!imagesOnly && <span className="block">
            <strong className="block">{t("resetPriorModels")}</strong>
            <span className="block max-h-[20dvh] overflow-y-auto break-words">
              {preview.result.distribution.length ? preview.result.distribution.map(row =>
                <span key={JSON.stringify([row.provider, row.model, row.dimensions])} className="block">
                  {t("resetPrevious", { model: row.model ?? t("resetUnknownModel"),
                    dimensions: row.dimensions ?? t("resetUnknownDimensions"), count: row.document_count })}
                  {row.provider && ` · ${row.provider}`}
                </span>) : t("resetNoDocuments")}
            </span>
          </span>}
          <span className="block">{t("resetCost")}</span>
          <strong className="block break-words text-foreground">{t("resetCheckedTarget", {
            model: preview.result.target.model, dimensions: preview.result.target.dimensions,
          })}</strong>
        </span>}
        confirmLabel={t(imagesOnly ? "resetImageConfirm" : "resetConfirm")}
        destructive={!imagesOnly}
        onConfirm={confirm}
      />
    </div>
  );
}
