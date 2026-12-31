"use client";

import * as React from "react";
import { useTranslations } from "next-intl";
import {
  ArrowRight,
  CheckCircle2,
  Eye,
  FileCheck2,
  FileText,
  FolderOpen,
  Layers3,
  Loader2,
  Pause,
  Play,
  RotateCcw,
  ScanLine,
  ShieldCheck,
  UploadCloud,
  X,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import { SOURCE } from "./generate-data";
import { SAMPLE_PDF, validateInspectionFile, type InspectionRun } from "./inspection-data";
import { InspectionReport } from "./inspection-report";
import { SourceFilePreview } from "./source-file-preview";
import { ProcessTimeline } from "./process-timeline";
import { useDemoProcess } from "./use-demo-process";

interface SelectedDocument {
  name: string;
  size?: number;
}

function fileSize(size: number): string {
  return size < 1024 * 1024 ? `${Math.max(1, Math.round(size / 1024))} KB` : `${(size / (1024 * 1024)).toFixed(1)} MB`;
}

export function InspectionWorkbench() {
  const t = useTranslations("PcdInspection");
  const stages = React.useMemo(
    () => ([1, 2, 3, 4, 5] as const).map((index) => ({ title: t(`stage${index}`), detail: t(`stage${index}Detail`) })),
    [t],
  );
  const process = useDemoProcess({ stages, durationMs: 8_000 });
  const [document, setDocument] = React.useState<SelectedDocument | null>(null);
  const [run, setRun] = React.useState<InspectionRun | null>(null);
  const [preview, setPreview] = React.useState(false);
  const [reading, setReading] = React.useState(false);
  const [dragging, setDragging] = React.useState(false);
  const [error, setError] = React.useState<string | null>(null);
  const inputRef = React.useRef<HTMLInputElement>(null);
  const selectionId = React.useRef(0);
  const busy = process.status === "running" || process.status === "paused";

  React.useEffect(
    () => () => {
      selectionId.current += 1;
    },
    [],
  );

  const clear = () => {
    selectionId.current += 1;
    setDocument(null);
    setRun(null);
    setPreview(false);
    setReading(false);
    setError(null);
    setDragging(false);
    process.reset();
    if (inputRef.current) inputRef.current.value = "";
  };

  const selectFile = async (file: File) => {
    if (busy) return;
    const id = ++selectionId.current;
    const invalid = validateInspectionFile(file);
    setPreview(false);
    setRun(null);
    setDocument(null);
    setError(null);
    process.reset();
    if (invalid) {
      setReading(false);
      setError(t(invalid));
      return;
    }
    setReading(true);
    try {
      const isPdf = /\.pdf$/i.test(file.name);
      const bytes = await (isPdf ? file.slice(0, 5) : file).arrayBuffer();
      if (id !== selectionId.current) return;
      if (isPdf && new TextDecoder().decode(bytes) !== "%PDF-") {
        setError(t("errorPdf"));
        return;
      }
      if (!isPdf) {
        try {
          new TextDecoder("utf-8", { fatal: true }).decode(bytes);
        } catch {
          setError(t("errorEncoding"));
          return;
        }
      }
      setDocument({ name: file.name, size: file.size });
    } catch {
      if (id === selectionId.current) setError(t("errorRead"));
    } finally {
      if (id === selectionId.current) setReading(false);
    }
  };

  const start = () => {
    if (!document || reading || busy) return;
    setPreview(false);
    setRun({
      startedAt: new Date().toISOString(),
      id: `QA-${new Date().toISOString().slice(0, 10).replaceAll("-", "")}-${String(Date.now()).slice(-5)}`,
    });
    process.start();
  };

  const onFiles = (files: FileList | null) => {
    if (!files?.length) return;
    if (files.length !== 1) {
      setError(t("errorMultiple"));
      return;
    }
    void selectFile(files[0]);
  };

  return (
    <div className="relative isolate grid h-full min-h-0 auto-rows-max grid-cols-1 overflow-auto rounded-xl border border-slate-200 bg-white shadow-sm dark:border-slate-700 dark:bg-slate-900 lg:auto-rows-auto lg:grid-cols-[320px_minmax(0,1fr)] lg:grid-rows-1 lg:overflow-clip [contain:layout_paint]">
      <aside className="flex min-h-[680px] flex-col border-b border-slate-200 bg-white dark:border-slate-700 dark:bg-slate-900 lg:min-h-0 lg:border-b-0 lg:border-r">
        <div className="min-h-0 flex-1 space-y-6 overflow-y-auto p-5">
          <section>
            <div className="mb-3 flex items-start justify-between gap-2">
              <div>
                <h2 className="text-sm font-semibold text-slate-800 dark:text-slate-100">{t("uploadTitle")}</h2>
                <p className="mt-1 text-[11px] leading-relaxed text-slate-400">{t("uploadCaption")}</p>
              </div>
              <span className="font-mono text-[10px] text-slate-300">01</span>
            </div>
            <input
              ref={inputRef}
              type="file"
              accept=".pdf,.md"
              className="hidden"
              aria-label={t("fileAria")}
              disabled={busy}
              onChange={(event) => {
                onFiles(event.target.files);
                event.target.value = "";
              }}
            />
            {!document ? (
              <button
                type="button"
                disabled={busy}
                onClick={() => inputRef.current?.click()}
                onDragOver={(event) => {
                  event.preventDefault();
                  if (!busy) setDragging(true);
                }}
                onDragLeave={() => setDragging(false)}
                onDrop={(event) => {
                  event.preventDefault();
                  setDragging(false);
                  if (!busy) onFiles(event.dataTransfer.files);
                }}
                className={cn(
                  "flex w-full flex-col items-center rounded-xl border border-dashed px-4 py-6 text-center transition-all focus-visible:outline-blue-500 active:scale-[0.99]",
                  dragging
                    ? "border-blue-500 bg-blue-50 dark:bg-blue-950"
                    : "border-slate-300 bg-slate-50/50 hover:border-blue-400 hover:bg-blue-50/40 dark:border-slate-600 dark:bg-slate-800/40",
                )}
              >
                <span className="mb-3 grid size-11 place-items-center rounded-xl border border-slate-200 bg-white text-blue-500 shadow-sm dark:border-slate-700 dark:bg-slate-800">
                  {reading ? <Loader2 className="size-5 animate-spin" /> : <UploadCloud className="size-5" />}
                </span>
                <span className="text-xs font-medium text-slate-700 dark:text-slate-200">
                  {t(reading ? "reading" : "dropTitle")}
                </span>
                <span className="mt-1 text-[11px] text-slate-400">{t("dropDescription")}</span>
                <span className="mt-3 text-[10px] text-slate-400">{t("fileTypes")}</span>
              </button>
            ) : (
              <div className="rounded-xl border border-blue-100 bg-blue-50/40 p-3.5 dark:border-blue-900 dark:bg-blue-950/30">
                <div className="flex items-center gap-2.5">
                  <span className="grid size-9 shrink-0 place-items-center rounded-lg bg-white text-blue-600 shadow-sm dark:bg-slate-800">
                    <FileText className="size-5" />
                  </span>
                  <div className="min-w-0 flex-1">
                    <p className="text-[11px] font-medium text-slate-600 dark:text-slate-300">
                      {document.size === undefined ? t("sample") : fileSize(document.size)} ·{" "}
                      {/\.pdf$/i.test(document.name) ? "PDF" : "Markdown"}
                    </p>
                    <div className="mt-1 flex items-center gap-1.5 text-[10px] text-blue-600 dark:text-blue-300">
                      <CheckCircle2 className="size-3" />
                      {t("linked")}
                    </div>
                  </div>
                  <button
                    type="button"
                    onClick={clear}
                    disabled={busy}
                    aria-label={t("removeFile")}
                    className="rounded p-0.5 text-slate-400 hover:bg-white hover:text-slate-600 disabled:opacity-30"
                  >
                    <X className="size-3.5" />
                  </button>
                </div>
                <p className="mt-2 select-all break-words text-[11px] font-medium leading-5 text-slate-800 dark:text-slate-100">
                  {document.name}
                </p>
              </div>
            )}
            {document ? (
              <Button
                variant="outline"
                size="sm"
                onClick={() => setPreview(!preview)}
                className="mt-2.5 w-full border-slate-200 text-xs dark:border-slate-700"
              >
                <Eye />
                {t("preview")}
              </Button>
            ) : (
              <Button
                variant="outline"
                size="sm"
                disabled={reading}
                onClick={() => {
                  clear();
                  setDocument({ name: SAMPLE_PDF });
                }}
                className="mt-2.5 w-full border-blue-200 text-xs text-blue-700 dark:border-blue-900 dark:text-blue-300"
              >
                <FileText />
                {t("loadSample")}
              </Button>
            )}
            <p className="mt-2.5 flex items-center justify-center gap-1 text-[10px] text-slate-400">
              <ShieldCheck className="size-3" />
              {t("localOnly")}
            </p>
            {error && (
              <p
                role="alert"
                className="mt-3 rounded-lg border border-rose-100 bg-rose-50 px-3 py-2 text-xs text-rose-700 dark:border-rose-900 dark:bg-rose-950 dark:text-rose-200"
              >
                {error}
              </p>
            )}
          </section>

          <div className="border-t border-slate-100 pt-4 dark:border-slate-800">
            <ProcessTimeline process={process} stages={stages} />
          </div>
        </div>
        <div className="flex shrink-0 items-center gap-2 border-t border-slate-100 bg-white p-4 dark:border-slate-800 dark:bg-slate-900">
          {busy ? (
            <Button
              onClick={process.status === "paused" ? process.resume : process.pause}
              className="flex-1 bg-blue-600 text-white hover:bg-blue-700 active:scale-[0.98]"
            >
              {process.status === "paused" ? <Play /> : <Pause />}
              {t(process.status === "paused" ? "resume" : "pause")}
            </Button>
          ) : (
            <Button
              onClick={start}
              disabled={!document || reading}
              className="flex-1 bg-blue-600 text-white hover:bg-blue-700 active:scale-[0.98]"
            >
              <ScanLine />
              {t(process.status === "complete" ? "rerun" : "start")}
            </Button>
          )}
          <Button variant="outline" size="icon" onClick={clear} title={t("clear")} aria-label={t("clear")}>
            <RotateCcw />
          </Button>
        </div>
      </aside>

      <section className="relative flex min-h-[540px] min-w-0 flex-col overflow-clip bg-slate-50/80 dark:bg-slate-950/40 lg:min-h-0">
        {preview && document ? (
          <SourceFilePreview onClose={() => setPreview(false)} />
        ) : (
          <>
            <div className="flex h-14 shrink-0 items-center justify-between gap-3 border-b border-slate-200 bg-white/80 px-5 dark:border-slate-700 dark:bg-slate-900/80">
              <div className="flex items-center gap-2 text-xs font-medium text-slate-600 dark:text-slate-300">
                <ClipboardIcon />
                {t("reportTitle")}
              </div>
              <span className="flex items-center gap-1.5 text-[10px] text-slate-400">
                <span
                  className={cn(
                    "size-1.5 rounded-full",
                    process.status === "complete"
                      ? "bg-emerald-500"
                      : busy
                        ? "animate-pulse bg-blue-500 motion-reduce:animate-none"
                        : "bg-slate-300",
                  )}
                />
                {t(process.status === "complete" ? "complete" : busy ? "working" : "ready")}
              </span>
            </div>
            <div className="min-h-0 flex-1 overflow-auto">
              {process.status === "complete" && run ? (
                <InspectionReport key={run.id} run={run} />
              ) : busy ? (
                <div className="mx-auto w-full max-w-[850px] p-7 lg:p-10">
                  <div className="mb-7 flex items-center gap-4">
                    <div className="relative grid size-14 shrink-0 place-items-center rounded-2xl border border-blue-100 bg-white text-blue-600 shadow-sm dark:border-blue-900 dark:bg-slate-900">
                      <ScanLine
                        className={cn(
                          "size-6",
                          process.status === "running" && "animate-pulse motion-reduce:animate-none",
                        )}
                      />
                      <span className="absolute -bottom-1 -right-1 grid size-5 place-items-center rounded-full bg-blue-600 text-white">
                        <Loader2
                          className={cn(
                            "size-3",
                            process.status === "running" && "animate-spin motion-reduce:animate-none",
                          )}
                        />
                      </span>
                    </div>
                    <div>
                      <h2 className="text-base font-semibold text-slate-800 dark:text-slate-100">
                        {t("progressTitle")}
                      </h2>
                      <p className="mt-1 text-xs leading-relaxed text-slate-400">
                        {stages[Math.min(process.stageIndex, stages.length - 1)].detail}
                      </p>
                    </div>
                  </div>
                  <div className="mb-5 h-1 overflow-hidden rounded-full bg-blue-100 dark:bg-blue-950">
                    <div
                      style={{ width: `${process.progress}%` }}
                      className="h-full rounded-full bg-blue-500 transition-[width] duration-300 motion-reduce:transition-none"
                    />
                  </div>
                  <ReportSkeleton running={process.status === "running"} />
                  <p className="mt-5 text-center text-[11px] text-slate-400">{t("remainingNote")}</p>
                </div>
              ) : (
                <div className="flex h-full min-h-[480px] flex-col items-center justify-center px-8 py-10 text-center">
                  <div className="relative mb-7">
                    <div className="absolute -inset-8 rounded-full bg-blue-100/30 blur-2xl dark:bg-blue-950/30" />
                    <div className="relative flex h-36 w-28 -rotate-[5deg] flex-col gap-2.5 rounded-xl border border-slate-200 bg-white px-4 py-5 shadow-sm dark:border-slate-700 dark:bg-slate-900">
                      <div className="mb-2 h-2 w-10 rounded bg-slate-200 dark:bg-slate-700" />
                      {[100, 80, 90, 60].map((width, index) => (
                        <div
                          key={index}
                          style={{ width: `${width}%` }}
                          className="h-1.5 rounded bg-slate-100 dark:bg-slate-800"
                        />
                      ))}
                      <div className="absolute -bottom-2 -right-5 grid size-12 place-items-center rounded-xl border border-blue-100 bg-blue-50 text-blue-600 shadow-sm dark:border-blue-800 dark:bg-blue-950">
                        <ShieldCheck className="size-6" />
                      </div>
                    </div>
                  </div>
                  <h2 className="text-lg font-semibold tracking-tight text-slate-700 dark:text-slate-200">
                    {t("emptyTitle")}
                  </h2>
                  <p className="mt-3 max-w-sm whitespace-pre-line text-xs leading-6 text-slate-400">
                    {t("emptySubtitle")}
                  </p>
                  <div className="mt-3 space-y-1 text-xs text-slate-500 dark:text-slate-400">
                    <p className="select-all break-words">{SOURCE.form.docNo}</p>
                    <p className="select-all break-words">{SOURCE.previous.docNo}</p>
                  </div>
                  <div className="mt-8 flex flex-wrap items-center justify-center gap-3 text-[10px] text-slate-400">
                    {(
                      [
                        [FolderOpen, "emptyStep1"],
                        [Layers3, "emptyStep2"],
                        [FileCheck2, "emptyStep3"],
                      ] as const
                    ).map(([Icon, key], index) => {
                      const Glyph = Icon as typeof FolderOpen;
                      return (
                        <React.Fragment key={key}>
                          {index > 0 && <ArrowRight className="size-3 text-slate-300" />}
                          <span className="flex items-center gap-1.5">
                            <Glyph className="size-3.5" />
                            {t(key)}
                          </span>
                        </React.Fragment>
                      );
                    })}
                  </div>
                </div>
              )}
            </div>
          </>
        )}
      </section>
    </div>
  );
}

function ClipboardIcon() {
  return <FileCheck2 className="size-4 text-blue-500" />;
}

function ReportSkeleton({ running }: { running: boolean }) {
  return (
    <div
      aria-hidden="true"
      className={cn(
        "overflow-hidden rounded-xl border border-slate-200 bg-white p-6 dark:border-slate-700 dark:bg-slate-900",
        running && "animate-pulse motion-reduce:animate-none",
      )}
    >
      <div className="mb-6 flex justify-between">
        <div className="h-3 w-32 rounded bg-slate-100 dark:bg-slate-800" />
        <div className="h-3 w-16 rounded bg-blue-50 dark:bg-blue-950" />
      </div>
      <div className="grid grid-cols-3 gap-5 border-b pb-4">
        {[0, 1, 2].map((key) => (
          <div key={key} className="h-2 w-16 rounded bg-slate-100 dark:bg-slate-800" />
        ))}
      </div>
      {[0, 1, 2, 3].map((row) => (
        <div key={row} className="grid grid-cols-3 gap-5 border-b border-slate-50 py-6 dark:border-slate-800">
          {[0, 1, 2].map((col) => (
            <div key={col} className="space-y-2">
              <div className="h-2 w-4/5 rounded bg-slate-100 dark:bg-slate-800" />
              <div className="h-2 w-full rounded bg-slate-50 dark:bg-slate-800" />
              <div className="h-2 w-3/5 rounded bg-slate-50 dark:bg-slate-800" />
            </div>
          ))}
        </div>
      ))}
    </div>
  );
}
