"use client";

import Link from "next/link";
import * as React from "react";
import { Eye, EyeOff, FileText, Network, Puzzle, Trash2 } from "lucide-react";
import { useLocale, useTranslations } from "next-intl";
import { toast } from "sonner";

import { api, ApiError } from "@/lib/api";
import type { Source } from "@/lib/types";
import { relativeTime } from "@/lib/format";
import { cn } from "@/lib/utils";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Checkbox } from "@/components/ui/checkbox";
import { EditSourceDialog } from "@/components/features/edit-source-dialog";
import { SourceModelNames } from "@/components/features/model-names";
import { useApp } from "@/components/features/app-shell";
import { SourceIdCopy } from "@/components/features/source-id-copy";
import { SourceDeletionStatus, useSourceDeletion } from "./source-deletion";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";

export function SourceCard({
  source: currentSource,
  onChanged,
  selected,
  onSelectedChange,
}: {
  source: Source;
  onChanged?: () => void;
  selected?: boolean;
  onSelectedChange?: (selected: boolean) => void;
}) {
  const t = useTranslations("SourceCard");
  const knowledgeT = useTranslations("Knowledge");
  const locale = useLocale();
  const [confirmDelete, setConfirmDelete] = React.useState(false);
  const [deletionSnapshot, setDeletionSnapshot] = React.useState<Source | null>(null);
  const [togglingHidden, setTogglingHidden] = React.useState(false);
  const { capabilities, timezone } = useApp();
  const deletion = useSourceDeletion(currentSource, onChanged);
  // Cleanup can remove model metadata and change the timestamp while the card is still visible.
  const source = deletion.active && deletionSnapshot?.id === currentSource.id ? deletionSnapshot : currentSource;
  const isHidden = Boolean(source.hidden);

  async function toggleHidden() {
    if (togglingHidden || deletion.active) return;
    setTogglingHidden(true);
    try {
      const nextHidden = !isHidden;
      await api.updateSource(source.id, { hidden: nextHidden });
      toast.success(nextHidden ? t("hiddenToast") : t("unhiddenToast"));
      onChanged?.();
    } catch (error) {
      toast.error(error instanceof ApiError ? error.message : t("toggleHiddenFailed"));
    } finally {
      setTogglingHidden(false);
    }
  }

  return (
    <div className={cn(
      "group/source relative flex h-full min-w-0 flex-col rounded-lg border bg-card p-5 shadow-soft transition-all duration-150 ease-smooth hover:border-foreground/15 hover:shadow-lift",
      isHidden && "border-dashed opacity-75",
      selected && "border-primary/60 bg-primary/[0.025] ring-1 ring-primary/30",
    )}>
      {onSelectedChange && <div className="absolute left-5 top-5 z-20 grid size-6 place-items-center">
        <Checkbox
          checked={selected}
          disabled={deletion.active}
          aria-label={knowledgeT("selectSource", { name: source.name })}
          onCheckedChange={(value) => onSelectedChange(value === true)}
          onClick={(event) => event.stopPropagation()}
          className="bg-background/95 shadow-soft"
        />
      </div>}
      {!deletion.active && <Link
        href={`/knowledge/${source.id}`}
        className="absolute inset-0 z-0 rounded-lg outline-none focus-visible:ring-2 focus-visible:ring-ring"
        aria-label={source.name}
      >
        <span className="sr-only">{source.name}</span>
      </Link>}

      <div className="pointer-events-none relative z-10 flex h-full min-w-0 flex-col">
        <div className={cn(
          "flex min-w-0 items-start justify-between gap-2 pr-32",
          onSelectedChange && "pl-7",
        )}>
          <div className="flex min-w-0 flex-wrap items-center gap-2">
            <h3 className="min-w-0 break-words font-display text-lg font-medium leading-tight text-foreground">
              {source.name}
            </h3>
            {isHidden && (
              <Badge variant="outline" className="gap-1 text-[11px] font-normal text-muted-foreground">
                <EyeOff className="size-3" />
                {t("hiddenBadge")}
              </Badge>
            )}
          </div>
        </div>
        <p className="mb-3 mt-1.5 line-clamp-2 min-h-[2.5rem] text-sm text-muted-foreground">
          {source.description || t("noDescription")}
        </p>
        <SourceModelNames source={source} currentExtractor={capabilities?.extraction_model} className="mb-3" />
        <SourceIdCopy
          sourceId={source.id}
          className="pointer-events-auto mb-3"
        />
        <div className="mt-auto flex flex-wrap items-center gap-x-4 gap-y-2 border-t pt-3 text-xs tabular-nums text-muted-foreground">
          <span className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap">
            <FileText className="size-3.5 shrink-0" />
            {t("documents", { count: source.document_count })}
          </span>
          <span className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap">
            <Puzzle className="size-3.5 shrink-0" />
            {t("chunks", { count: source.chunk_count })}
          </span>
          <span className="inline-flex shrink-0 items-center gap-1.5 whitespace-nowrap">
            <Network className="size-3.5 shrink-0" />
            {t("events", { count: source.event_count })}
          </span>
          <span className="ml-auto shrink-0 whitespace-nowrap">
            {relativeTime(source.updated_at, timezone, locale)}
          </span>
        </div>
      </div>

      <div className={cn(
        "absolute right-5 top-5 z-20 flex items-center gap-1",
        !deletion.active && "opacity-0 transition-opacity group-hover/source:opacity-100 group-focus-within/source:opacity-100",
      )}>
        <SourceDeletionStatus deletion={deletion} />
        {!deletion.active && <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              disabled={togglingHidden}
              aria-label={isHidden ? t("unhideSource") : t("hideSource")}
              title={isHidden ? t("unhideSource") : t("hideSource")}
              onClick={() => void toggleHidden()}
              className="bg-background/95 text-muted-foreground shadow-soft backdrop-blur-sm hover:text-foreground"
            >
              {isHidden ? <Eye className="size-4" /> : <EyeOff className="size-4" />}
            </Button>
          </TooltipTrigger>
          <TooltipContent side="bottom">
            {isHidden ? t("unhideSourceHint") : t("hideSourceHint")}
          </TooltipContent>
        </Tooltip>}
        {!deletion.active && <EditSourceDialog
          source={source}
          onUpdated={onChanged}
          tooltipSide="bottom"
          buttonClassName="bg-background/95 shadow-soft backdrop-blur-sm"
        />}
        {!deletion.active && <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon"
              aria-label={t("delete")}
              title={t("delete")}
              onClick={() => setConfirmDelete(true)}
              className="bg-background/95 text-muted-foreground shadow-soft backdrop-blur-sm hover:text-destructive"
            >
              <Trash2 className="size-4" />
            </Button>
          </TooltipTrigger>
          <TooltipContent side="bottom">{t("delete")}</TooltipContent>
        </Tooltip>}
      </div>

      <ConfirmDialog
        open={confirmDelete}
        onOpenChange={setConfirmDelete}
        title={t("delete")}
        description={t("deleteDescription", { name: source.name })}
        confirmLabel={t("delete")}
        onConfirm={() => {
          setDeletionSnapshot(source);
          return deletion.submit();
        }}
      />
    </div>
  );
}
