"use client";

import { Check, Circle, Loader2Icon } from "lucide-react";
import { useTranslations } from "next-intl";

import { cn } from "@/lib/utils";

export const DELETE_STAGES = [
  "preparing",
  "engine_data",
  "image_vectors",
  "files",
  "completed",
] as const;

export type DeleteStage = (typeof DELETE_STAGES)[number];

const DELETE_STAGE_SET = new Set<string>(DELETE_STAGES);

export function isDeleteStage(value: string | null | undefined): value is DeleteStage {
  return typeof value === "string" && DELETE_STAGE_SET.has(value);
}

type DeleteStageListProps = {
  stage: string | null | undefined;
  namespace: "DocumentProcessing" | "SourceCard";
  compact?: boolean;
  className?: string;
};

export function DeleteStageList({ stage, namespace, compact = false, className }: DeleteStageListProps) {
  const t = useTranslations(namespace);
  const currentIndex = isDeleteStage(stage) ? DELETE_STAGES.indexOf(stage) : -1;
  const allDone = stage === "completed";
  const iconClass = compact ? "size-3" : "size-3.5";

  return (
    <ol
      aria-label={t("deleteProgress")}
      className={cn("space-y-0.5", compact ? "text-[11px]" : "text-xs", className)}
    >
      {DELETE_STAGES.map((value, index) => {
        const done = allDone || (currentIndex >= 0 && index < currentIndex);
        const active = !allDone && index === currentIndex;
        return (
          <li
            key={value}
            aria-current={active ? "step" : undefined}
            className={cn(
              "flex items-center gap-1.5",
              done && "text-muted-foreground",
              active && "text-foreground",
              !done && !active && "text-muted-foreground/50",
            )}
          >
            {done ? (
              <Check aria-hidden className={cn("shrink-0", iconClass)} />
            ) : active ? (
              <Loader2Icon aria-hidden className={cn("shrink-0 animate-spin", iconClass)} />
            ) : (
              <Circle aria-hidden className={cn("shrink-0", iconClass)} />
            )}
            <span className="min-w-0 truncate">{t(`deleteStages.${value}`)}</span>
          </li>
        );
      })}
    </ol>
  );
}
