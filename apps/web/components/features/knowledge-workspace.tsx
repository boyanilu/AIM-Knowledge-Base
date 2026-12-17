"use client";

import * as React from "react";
import Link from "next/link";
import { useLocale, useTranslations } from "next-intl";
import {
  ArrowLeft,
  ChevronRight,
  Download,
  Eye,
  EyeOff,
  Files,
  Layers,
  LayoutGrid,
  List,
  Plus,
  RotateCw,
  Upload,
} from "lucide-react";
import { AnimatePresence, motion } from "motion/react";
import { toast } from "sonner";

import { api, ApiError } from "@/lib/api";
import { relativeTime } from "@/lib/format";
import type { Source } from "@/lib/types";
import { dispatchUniverseSourceFocus } from "@/lib/universe-events";
import { cn } from "@/lib/utils";
import { useApp } from "@/components/features/app-shell";
import { CreateSourceDialog } from "@/components/features/create-source-dialog";
import { EmptyState } from "@/components/features/empty-state";
import { useKnowledgeWorkspace } from "@/components/features/knowledge-provider";
import { useOctxImports } from "@/components/features/octx-import-provider";
import { KnowledgeSourceWorkspace } from "@/components/features/knowledge-source-workspace";
import { KnowledgeBundleExportDialog } from "@/components/features/knowledge-bundle-export-dialog";
import { KnowledgeBundleImportDialog } from "@/components/features/knowledge-bundle-import-dialog";
import { SourceModelNames } from "@/components/features/model-names";
import { PageHeader } from "@/components/features/page-header";
import { SourceCard } from "@/components/features/source-card";
import { SourceDeletionStatus, useSourceDeletion } from "./source-deletion";
import { SourceIdCopy } from "@/components/features/source-id-copy";
import { SourceCreateForm } from "@/components/features/source-create-form";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Skeleton } from "@/components/ui/skeleton";
import { Spinner } from "@/components/ui/spinner";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import styles from "./knowledge-workspace.module.css";

type View = "grid" | "list";
type KnowledgeWorkspaceVariant = "normal" | "compact";

export async function loadKnowledgeWorkspace(
  variant: KnowledgeWorkspaceVariant,
  loader: Pick<ReturnType<typeof useKnowledgeWorkspace>, "ensureLoaded" | "refresh">,
) {
  return variant === "normal" ? loader.refresh() : loader.ensureLoaded();
}

export function setKnowledgeSourceSelected(
  selectedIds: ReadonlySet<string>,
  sourceId: string,
  selected: boolean,
) {
  const next = new Set(selectedIds);
  if (selected) next.add(sourceId);
  else next.delete(sourceId);
  return next;
}

export function setAllKnowledgeSourcesSelected(sources: readonly Source[], selected: boolean) {
  return new Set(selected ? sources.map((source) => source.id) : []);
}

export function sourcesNeedingHiddenChange(sources: readonly Source[], hidden: boolean) {
  return sources.filter((source) => Boolean(source.hidden) !== hidden);
}

export async function updateSourcesHidden(
  sources: readonly Source[],
  hidden: boolean,
  update: (sourceId: string, hidden: boolean) => Promise<unknown>,
) {
  const targets = sourcesNeedingHiddenChange(sources, hidden);
  const results = await Promise.allSettled(targets.map((source) => update(source.id, hidden)));
  const failures = results.filter(
    (result): result is PromiseRejectedResult => result.status === "rejected",
  );
  return {
    attempted: targets.length,
    failed: failures.length,
    firstError: failures[0]?.reason,
  };
}

export function KnowledgeBundleExportButtons({
  selectedCount,
  disabled,
  onBatchExport,
  onExportAll,
}: {
  selectedCount: number;
  disabled: boolean;
  onBatchExport: () => void;
  onExportAll: () => void;
}) {
  const t = useTranslations("Knowledge");
  return (
    <>
      <Button
        type="button"
        size="sm"
        variant={selectedCount > 0 ? "default" : "outline"}
        disabled={disabled || selectedCount === 0}
        onClick={onBatchExport}
        aria-label={t("batchExportAria", { count: selectedCount })}
      >
        <Download />
        <span>{t("batchExport", { count: selectedCount })}</span>
      </Button>
      <Button
        type="button"
        size="sm"
        variant="outline"
        disabled={disabled}
        onClick={onExportAll}
        aria-label={t("exportAllSources")}
        title={t("exportAllSources")}
      >
        <Files />
        <span className="hidden lg:inline">{t("exportAllSources")}</span>
      </Button>
    </>
  );
}

export function KnowledgeSourceSelectionBar({
  sourceCount,
  selectedCount,
  onSelectAll,
  onBatchHidden,
  batchHiddenBusy = false,
  selectedHasVisible = false,
  selectedHasHidden = false,
}: {
  sourceCount: number;
  selectedCount: number;
  onSelectAll: (selected: boolean) => void;
  onBatchHidden?: (hidden: boolean) => void;
  batchHiddenBusy?: boolean;
  selectedHasVisible?: boolean;
  selectedHasHidden?: boolean;
}) {
  const t = useTranslations("Knowledge");
  const allSelected = sourceCount > 0 && selectedCount === sourceCount;
  return (
    <div className="flex flex-wrap items-center gap-x-4 gap-y-2 rounded-lg border bg-muted/20 px-4 py-2.5">
      <div className="flex min-h-6 items-center gap-2">
        <Checkbox
          id="knowledge-source-select-all"
          checked={allSelected}
          onCheckedChange={(value) => onSelectAll(value === true)}
          aria-label={allSelected ? t("clearAllSources") : t("selectAllSources")}
        />
        <label htmlFor="knowledge-source-select-all" className="cursor-pointer text-sm font-medium">
          {allSelected ? t("clearAllSources") : t("selectAllSources")}
        </label>
      </div>
      <span className="text-xs tabular-nums text-muted-foreground" aria-live="polite">
        {t("selectedSources", { count: selectedCount })}
      </span>
      {onBatchHidden && selectedCount > 0 && (
        <div className="ml-auto flex flex-wrap items-center gap-2">
          {selectedHasVisible && (
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={batchHiddenBusy}
              onClick={() => onBatchHidden(true)}
            >
              <EyeOff className="size-3.5" />
              {t("batchHide")}
            </Button>
          )}
          {selectedHasHidden && (
            <Button
              type="button"
              size="sm"
              variant="outline"
              disabled={batchHiddenBusy}
              onClick={() => onBatchHidden(false)}
            >
              <Eye className="size-3.5" />
              {t("batchUnhide")}
            </Button>
          )}
        </div>
      )}
    </div>
  );
}

export function SourceRow({
  source,
  first,
  onChanged,
  selected,
  onSelectedChange,
}: {
  source: Source;
  first: boolean;
  onChanged?: () => void;
  selected?: boolean;
  onSelectedChange?: (selected: boolean) => void;
}) {
  const t = useTranslations("Knowledge");
  const cardT = useTranslations("SourceCard");
  const locale = useLocale();
  const { capabilities, timezone } = useApp();
  const deletion = useSourceDeletion(source, onChanged);
  const [togglingHidden, setTogglingHidden] = React.useState(false);
  const isHidden = Boolean(source.hidden);

  async function toggleHidden() {
    if (togglingHidden || deletion.active) return;
    setTogglingHidden(true);
    try {
      const nextHidden = !isHidden;
      await api.updateSource(source.id, { hidden: nextHidden });
      toast.success(nextHidden ? cardT("hiddenToast") : cardT("unhiddenToast"));
      onChanged?.();
    } catch (error) {
      toast.error(error instanceof ApiError ? error.message : cardT("toggleHiddenFailed"));
    } finally {
      setTogglingHidden(false);
    }
  }

  return (
    <div
      className={cn(
        "group/source relative flex items-center gap-3 px-4 py-3 text-sm transition-colors hover:bg-muted/50 focus-within:bg-muted/60",
        !first && "border-t",
        isHidden && "opacity-75",
        selected && "bg-primary/[0.035]",
      )}
    >
      {!deletion.active && <Link
        href={`/knowledge/${source.id}`}
        className="absolute inset-0 z-0 outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring"
        aria-label={source.name}
      >
        <span className="sr-only">{source.name}</span>
      </Link>}
      {onSelectedChange && <div className="relative z-20 grid size-6 shrink-0 place-items-center">
        <Checkbox
          checked={selected}
          disabled={deletion.active}
          aria-label={t("selectSource", { name: source.name })}
          onCheckedChange={(value) => onSelectedChange(value === true)}
          onClick={(event) => event.stopPropagation()}
          className="bg-background"
        />
      </div>}
      <div className={cn(styles.rowIcon, "pointer-events-none relative z-10 size-9 shrink-0 place-items-center rounded-md bg-muted text-muted-foreground")}>
        <Layers className="size-4" />
      </div>
      <div className="pointer-events-none relative z-10 min-w-0 flex-1">
        <div className="flex min-w-0 items-center gap-2">
          <div className="truncate font-medium">{source.name}</div>
          {isHidden && (
            <Badge variant="outline" className="shrink-0 gap-1 text-[11px] font-normal text-muted-foreground">
              <EyeOff className="size-3" />
              {cardT("hiddenBadge")}
            </Badge>
          )}
        </div>
        {source.description && (
          <div className="truncate text-xs text-muted-foreground">{source.description}</div>
        )}
        <SourceModelNames source={source} currentExtractor={capabilities?.extraction_model} className="mt-0.5" />
      </div>
      <SourceIdCopy
        sourceId={source.id}
        className={cn(styles.rowId, "pointer-events-auto relative z-20")}
      />
      <div className={cn(styles.rowStats, "pointer-events-none relative z-10 shrink-0 items-center gap-4 text-xs tabular-nums text-muted-foreground")}>
        <span>{t("documentsCount", { count: source.document_count })}</span>
        <span>{t("chunksCount", { count: source.chunk_count })}</span>
        <span>{t("eventsCount", { count: source.event_count })}</span>
        <span>{relativeTime(source.updated_at, timezone, locale)}</span>
      </div>
      {!deletion.active && (
        <Button
          type="button"
          variant="ghost"
          size="icon"
          disabled={togglingHidden}
          aria-label={isHidden ? cardT("unhideSource") : cardT("hideSource")}
          title={isHidden ? cardT("unhideSourceHint") : cardT("hideSourceHint")}
          onClick={() => void toggleHidden()}
          className="pointer-events-auto relative z-20 size-8 shrink-0 text-muted-foreground hover:text-foreground"
        >
          {isHidden ? <Eye className="size-4" /> : <EyeOff className="size-4" />}
        </Button>
      )}
      <SourceDeletionStatus deletion={deletion} />
      {!deletion.active && <ChevronRight className="pointer-events-none relative z-10 size-4 shrink-0 text-muted-foreground" />}
    </div>
  );
}

function CompactSourceRow({
  source,
  onOpen,
  onChanged,
}: {
  source: Source;
  onOpen: (source: Source) => void;
  onChanged: () => void;
}) {
  const t = useTranslations("Knowledge");
  const locale = useLocale();
  const { capabilities, timezone } = useApp();
  const deletion = useSourceDeletion(source, onChanged);
  if (deletion.active) {
    return <div className="flex flex-wrap items-center gap-3 rounded-lg px-2.5 py-2.5">
      <div className="min-w-0 flex-1">
        <div className="truncate text-sm font-medium">{source.name}</div>
        <SourceModelNames source={source} currentExtractor={capabilities?.extraction_model} className="mt-0.5" />
      </div>
      <SourceDeletionStatus deletion={deletion} />
    </div>;
  }
  return (
    <button
      type="button"
      onClick={() => onOpen(source)}
      className="group/source flex w-full items-center gap-3 rounded-lg px-2.5 py-2.5 text-left outline-none transition-colors hover:bg-muted focus-visible:bg-muted focus-visible:ring-2 focus-visible:ring-ring"
    >
      <div className="grid size-9 shrink-0 place-items-center rounded-lg bg-muted text-muted-foreground transition-colors group-hover/source:text-foreground">
        <Layers className="size-4" />
      </div>
      <div className="min-w-0 flex-1">
        <div className="truncate text-sm font-medium">{source.name}</div>
        <div className="mt-0.5 flex items-center gap-1.5 truncate text-[11px] text-muted-foreground">
          <span>{t("documentsCount", { count: source.document_count })}</span>
          <span>·</span>
          <span>{t("eventsCount", { count: source.event_count })}</span>
          <span>·</span>
          <span>{relativeTime(source.updated_at, timezone, locale)}</span>
        </div>
        <SourceModelNames source={source} currentExtractor={capabilities?.extraction_model} className="mt-0.5" />
      </div>
      <ChevronRight className="size-3.5 shrink-0 text-muted-foreground/70 transition-transform group-hover/source:translate-x-0.5" />
    </button>
  );
}

export function KnowledgeWorkspace({
  variant = "normal",
  active = true,
}: {
  variant?: KnowledgeWorkspaceVariant;
  active?: boolean;
}) {
  const t = useTranslations("Knowledge");
  const { sources, error, ensureLoaded, refresh, addSource } = useKnowledgeWorkspace();
  const [view, setView] = React.useState<View>("grid");
  const [creating, setCreating] = React.useState(false);
  const [selectedSourceIds, setSelectedSourceIds] = React.useState<Set<string>>(new Set());
  const [exportScope, setExportScope] = React.useState<"selected" | "all" | null>(null);
  const [batchHiddenBusy, setBatchHiddenBusy] = React.useState(false);

  const selectedSourceItems = React.useMemo(
    () => (sources ?? []).filter((source) => selectedSourceIds.has(source.id)),
    [selectedSourceIds, sources],
  );
  const selectedHasVisible = selectedSourceItems.some((source) => !source.hidden);
  const selectedHasHidden = selectedSourceItems.some((source) => Boolean(source.hidden));

  async function handleBatchHidden(hidden: boolean) {
    if (batchHiddenBusy) return;
    const targets = sourcesNeedingHiddenChange(selectedSourceItems, hidden);
    if (targets.length === 0) return;
    setBatchHiddenBusy(true);
    try {
      const outcome = await updateSourcesHidden(targets, hidden, (sourceId, nextHidden) =>
        api.updateSource(sourceId, { hidden: nextHidden }),
      );
      if (outcome.failed === 0) {
        toast.success(hidden ? t("batchHiddenToast") : t("batchUnhiddenToast"));
      } else if (outcome.failed === outcome.attempted) {
        toast.error(
          outcome.firstError instanceof ApiError
            ? outcome.firstError.message
            : t("batchHiddenFailed"),
        );
      } else {
        toast.error(t("batchHiddenPartial", { failed: outcome.failed, total: outcome.attempted }));
      }
    } finally {
      // A partial failure still applied some PATCHes; refresh so the badges and
      // selection bar reflect what the server actually holds.
      try {
        await refresh();
      } finally {
        setBatchHiddenBusy(false);
      }
    }
  }
  const [importOpen, setImportOpen] = React.useState(false);
  const [selectedSource, setSelectedSource] = React.useState<{
    id: string;
    initialScreen: "documents" | "add";
  } | null>(null);

  const octxImport = useOctxImports();
  const importRunning = octxImport.tasks.some((task) =>
    !["ready", "failed", "cancelled", "expired", "decision_required"].includes(task.transfer.status),
  );

  const openImportPicker = React.useCallback(() => {
    if (!importRunning) setImportOpen(true);
  }, [importRunning]);

  React.useEffect(() => {
    if (active) void loadKnowledgeWorkspace(variant, { ensureLoaded, refresh });
  }, [active, ensureLoaded, refresh, variant]);

  React.useEffect(() => {
    if (!sources) return;
    const availableIds = new Set(sources.map((source) => source.id));
    setSelectedSourceIds((current) => {
      const next = new Set([...current].filter((id) => availableIds.has(id)));
      return next.size === current.size ? current : next;
    });
  }, [sources]);

  const selectSource = React.useCallback((sourceId: string, selected: boolean) => {
    setSelectedSourceIds((current) => setKnowledgeSourceSelected(current, sourceId, selected));
  }, []);

  React.useEffect(() => {
    if (variant !== "normal") return;
    const saved = window.localStorage.getItem("sag:knowledge-view");
    if (saved === "list") setView("list");
  }, [variant]);

  const changeView = (next: View) => {
    setView(next);
    window.localStorage.setItem("sag:knowledge-view", next);
  };

  const selectedSources = (sources ?? []).filter((source) => selectedSourceIds.has(source.id));
  const exportSources = exportScope === "all" ? sources ?? [] : selectedSources;

  if (variant === "compact") {
    if (selectedSource) {
      return (
        <KnowledgeSourceWorkspace
          key={selectedSource.id}
          sourceId={selectedSource.id}
          initialScreen={selectedSource.initialScreen}
          active={active}
          onBack={() => setSelectedSource(null)}
          onSourceChanged={refresh}
        />
      );
    }

    return (
      <div className="flex h-full min-h-0 flex-col bg-background/30">
        <div className="flex h-11 shrink-0 items-center gap-2 border-b px-3">
          {creating ? (
            <>
              <Button
                type="button"
                variant="ghost"
                size="icon"
                className="size-7"
                onClick={() => setCreating(false)}
                aria-label={t("back")}
              >
                <ArrowLeft className="size-3.5" />
              </Button>
              <span className="min-w-0 flex-1 truncate text-xs font-medium">{t("newSource")}</span>
            </>
          ) : (
            <>
              <div className="min-w-0 flex-1">
                <p className="text-xs font-medium">{t("title")}</p>
                <p className="text-[10px] text-muted-foreground">
                  {sources === null ? t("syncing") : t("sourcesCount", { count: sources.length })}
                </p>
              </div>
              <Button
                type="button"
                variant="ghost"
                size="icon"
                className="size-7"
                onClick={() => void refresh()}
                aria-label={t("refresh")}
                title={t("refresh")}
              >
                <RotateCw className="size-3.5" />
              </Button>
              <Button
                type="button"
                variant="ghost"
                size="icon"
                className="size-7"
                onClick={() => setCreating(true)}
                aria-label={t("newSource")}
                title={t("newSource")}
              >
                <Plus className="size-3.5" />
              </Button>
            </>
          )}
        </div>

        <AnimatePresence mode="wait" initial={false}>
          {creating ? (
            <motion.div
              key="create"
              initial={{ opacity: 0, x: 8 }}
              animate={{ opacity: 1, x: 0 }}
              exit={{ opacity: 0, x: -8 }}
              className="min-h-0 flex-1 overflow-y-auto p-4"
            >
              <p className="mb-4 text-xs leading-5 text-muted-foreground">
                {t("compactCreateDescription")}
              </p>
              <SourceCreateForm
                compact
                onCancel={() => setCreating(false)}
                onCreated={(source) => {
                  addSource(source);
                  setCreating(false);
                  setSelectedSource({ id: source.id, initialScreen: "add" });
                }}
              />
            </motion.div>
          ) : (
            <motion.div
              key="sources"
              initial={{ opacity: 0, x: -8 }}
              animate={{ opacity: 1, x: 0 }}
              exit={{ opacity: 0, x: 8 }}
              className="min-h-0 flex-1 overflow-y-auto p-2"
            >
              {error && (
                <div className="mb-2 flex items-center justify-between gap-2 rounded-md bg-destructive/8 px-3 py-2 text-xs text-destructive">
                  <span className="truncate">{error}</span>
                  <button type="button" onClick={() => void refresh()} className="font-medium">
                    {t("retry")}
                  </button>
                </div>
              )}
              {sources === null ? (
                <div className="space-y-2 p-1">
                  {Array.from({ length: 4 }).map((_, index) => (
                    <Skeleton key={index} className="h-14 rounded-lg" />
                  ))}
                </div>
              ) : sources.length === 0 ? (
                <div className="flex min-h-56 flex-col items-center justify-center px-6 text-center">
                  <div className="grid size-10 place-items-center rounded-xl bg-muted text-muted-foreground">
                    <Layers className="size-4" />
                  </div>
                  <p className="mt-3 text-sm font-medium">{t("emptyTitle")}</p>
                  <p className="mt-1 text-xs leading-5 text-muted-foreground">
                    {t("emptyCompactDescription")}
                  </p>
                  <Button size="sm" className="mt-4" onClick={() => setCreating(true)}>
                    <Plus className="size-3.5" />
                    {t("newSource")}
                  </Button>
                </div>
              ) : (
                <div className="space-y-0.5">
                  {sources.map((source) => (
                    <CompactSourceRow
                      key={source.id}
                      source={source}
                      onChanged={refresh}
                      onOpen={(item) => {
                        dispatchUniverseSourceFocus(item.id);
                        setSelectedSource({ id: item.id, initialScreen: "documents" });
                      }}
                    />
                  ))}
                </div>
              )}
            </motion.div>
          )}
        </AnimatePresence>
      </div>
    );
  }

  return (
    <div className={cn(styles.workspace, "flex flex-col gap-6 p-4 md:p-6")}>
      <PageHeader
        title={t("title")}
        description={t("description")}
        actions={
          <>
            <KnowledgeBundleExportButtons
              selectedCount={selectedSourceIds.size}
              disabled={!sources || sources.length === 0}
              onBatchExport={() => setExportScope("selected")}
              onExportAll={() => setExportScope("all")}
            />
            <ToggleGroup
              type="single"
              variant="outline"
              size="sm"
              value={view}
              onValueChange={(value) => value && changeView(value as View)}
              aria-label={t("viewAria")}
            >
              <ToggleGroupItem value="grid" aria-label={t("gridView")}>
                <LayoutGrid />
              </ToggleGroupItem>
              <ToggleGroupItem value="list" aria-label={t("listView")}>
                <List />
              </ToggleGroupItem>
            </ToggleGroup>
            <Tooltip>
              <TooltipTrigger asChild>
                <Button
                  type="button"
                  variant="outline"
                  size="icon"
                  onClick={openImportPicker}
                  disabled={importRunning}
                  aria-label={t("importOctx")}
                  title={t("importOctx")}
                >
                  {importRunning ? (
                    <Spinner className="size-4" />
                  ) : (
                    <Upload className="size-4" />
                  )}
                </Button>
              </TooltipTrigger>
              <TooltipContent side="bottom">{t("importOctx")}</TooltipContent>
            </Tooltip>
            <CreateSourceDialog
              onCreated={addSource}
              trigger={
                <Button size="icon" aria-label={t("newSource")} title={t("newSource")}>
                  <Plus />
                </Button>
              }
            />
          </>
        }
      />

      <div>
        {sources && sources.length > 0 && (
          <div className="mb-4">
            <KnowledgeSourceSelectionBar
              sourceCount={sources.length}
              selectedCount={selectedSourceIds.size}
              onSelectAll={(selected) => setSelectedSourceIds(setAllKnowledgeSourcesSelected(sources, selected))}
              onBatchHidden={(hidden) => void handleBatchHidden(hidden)}
              batchHiddenBusy={batchHiddenBusy}
              selectedHasVisible={selectedHasVisible}
              selectedHasHidden={selectedHasHidden}
            />
          </div>
        )}
        {error && (
          <div className="mb-4 flex items-center justify-between gap-3 rounded-lg border border-destructive/20 bg-destructive/8 px-4 py-3 text-sm text-destructive">
            <span>{error}</span>
            <Button variant="outline" size="sm" onClick={() => void refresh()}>
              {t("retry")}
            </Button>
          </div>
        )}
        {sources === null ? (
          <div className={styles.sourceGrid}>
            {Array.from({ length: 4 }).map((_, index) => (
              <Skeleton key={index} className="h-[168px]" />
            ))}
          </div>
        ) : sources.length === 0 ? (
          <EmptyState
            icon={Layers}
            title={t("emptyTitle")}
            description={t("emptyDescription")}
            action={<CreateSourceDialog onCreated={addSource} />}
          />
        ) : view === "grid" ? (
          <div className={cn(styles.sourceGrid, "animate-fade-in")}>
            {sources.map((source) => (
              <SourceCard
                key={source.id}
                source={source}
                onChanged={refresh}
                selected={selectedSourceIds.has(source.id)}
                onSelectedChange={(selected) => selectSource(source.id, selected)}
              />
            ))}
          </div>
        ) : (
          <div className="animate-fade-in overflow-hidden rounded-lg border">
            {sources.map((source, index) => (
              <SourceRow
                key={source.id}
                source={source}
                first={index === 0}
                onChanged={refresh}
                selected={selectedSourceIds.has(source.id)}
                onSelectedChange={(selected) => selectSource(source.id, selected)}
              />
            ))}
          </div>
        )}
      </div>
      <KnowledgeBundleExportDialog
        open={exportScope !== null}
        onOpenChange={(open) => {
          if (!open) setExportScope(null);
        }}
        sources={exportSources}
        allSources={exportScope === "all"}
      />
      <KnowledgeBundleImportDialog
        open={importOpen}
        onOpenChange={setImportOpen}
        onImported={() => void refresh()}
        onLegacyImport={octxImport.startImport}
      />
    </div>
  );
}
