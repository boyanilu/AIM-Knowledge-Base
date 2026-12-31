"use client";

import { Check, CirclePause, LoaderCircle } from "lucide-react";
import { useTranslations } from "next-intl";

import { cn } from "@/lib/utils";
import type { DemoProcess, DemoStage } from "./use-demo-process";

export function ProcessTimeline({ process, stages }: { process: DemoProcess; stages: readonly DemoStage[] }) {
  const t = useTranslations("PcdProcess");
  const isComplete = process.status === "complete";
  const isIdle = process.status === "idle";
  return (
    <section
      aria-label={t("title")}
      className="rounded-xl border border-slate-200/80 bg-slate-50/70 p-4 dark:border-slate-800 dark:bg-slate-950/40"
    >
      <div className="mb-3 flex items-center justify-between gap-2">
        <h3 className="text-xs font-semibold tracking-wide text-slate-700 dark:text-slate-300">{t("title")}</h3>
        <span
          className={cn(
            "text-[11px] font-medium tabular-nums",
            isComplete ? "text-emerald-600 dark:text-emerald-400" : "text-slate-500 dark:text-slate-400",
          )}
        >
          {isIdle ? t("idle") : isComplete ? t("complete") : process.status === "paused" ? t("paused") : t("running")}
          {!isIdle && <span className="ml-2 text-slate-400">{t("elapsed", { seconds: process.elapsedSeconds })}</span>}
        </span>
      </div>
      <div
        role="progressbar"
        aria-label={t("progress")}
        aria-valuemin={0}
        aria-valuemax={100}
        aria-valuenow={Math.round(process.progress)}
        className="h-1 overflow-hidden rounded-full bg-slate-200/80 dark:bg-slate-800"
      >
        <div
          className={cn(
            "h-full rounded-full transition-[width] duration-150 motion-reduce:transition-none",
            isComplete ? "bg-emerald-500" : "bg-blue-500",
          )}
          style={{ width: `${process.progress}%` }}
        />
      </div>
      <ol className={cn("mt-5", isComplete && "[@container(max-height:620px)]:hidden")}>
        {stages.map((stage, index) => {
          const done = isComplete || (!isIdle && index < process.stageIndex);
          const active = !isIdle && !isComplete && index === process.stageIndex;
          const last = index === stages.length - 1;
          return (
            <li
              key={index}
              aria-current={active ? "step" : undefined}
              className={cn(
                "relative flex gap-3",
                !last && "pb-4 [@container(max-height:620px)]:pb-0",
                !active && "[@container(max-height:620px)]:hidden",
              )}
            >
              {!last && (
                <span
                  aria-hidden="true"
                  className={cn(
                    "absolute bottom-0 left-[11px] top-6 w-px",
                    done ? "bg-blue-200 dark:bg-blue-900" : "bg-slate-200 dark:bg-slate-800",
                  )}
                />
              )}
              <span
                className={cn(
                  "relative z-[1] flex size-6 shrink-0 items-center justify-center rounded-full border text-[10px] font-semibold tabular-nums transition-colors motion-reduce:transition-none",
                  done
                    ? "border-blue-100 bg-blue-50 text-blue-600 dark:border-blue-900 dark:bg-blue-950 dark:text-blue-400"
                    : active
                      ? "border-blue-500 bg-blue-600 text-white shadow-[0_0_0_3px_rgba(59,130,246,0.10)]"
                      : "border-slate-200 bg-white text-slate-400 dark:border-slate-700 dark:bg-slate-900",
                )}
              >
                {done ? (
                  <Check aria-hidden="true" className="size-3" />
                ) : active ? (
                  process.status === "paused" ? (
                    <CirclePause aria-hidden="true" className="size-3.5" />
                  ) : (
                    <LoaderCircle aria-hidden="true" className="size-3.5 animate-spin motion-reduce:animate-none" />
                  )
                ) : (
                  String(index + 1).padStart(2, "0")
                )}
              </span>
              <div className="min-w-0 pt-0.5">
                <p
                  className={cn(
                    "text-xs font-medium leading-5",
                    active
                      ? "text-blue-700 dark:text-blue-300"
                      : done
                        ? "text-slate-700 dark:text-slate-300"
                        : "text-slate-400 dark:text-slate-500",
                  )}
                >
                  {stage.title}
                </p>
                {active && (
                  <p className="mt-1 text-[11px] leading-relaxed text-slate-500 dark:text-slate-400">{stage.detail}</p>
                )}
              </div>
            </li>
          );
        })}
      </ol>
      <p className="sr-only" aria-live="polite">
        {isComplete ? t("complete") : !isIdle ? stages[process.stageIndex]?.title : t("idle")}
      </p>
    </section>
  );
}
