"use client";

import * as React from "react";
import dynamic from "next/dynamic";
import { useTranslations } from "next-intl";
import {
  Clock,
  History,
  ImagePlus,
  Library,
  List,
  ScanLine,
  Search as SearchIcon,
  Sparkles,
  Waypoints,
  X,
} from "lucide-react";
import { toast } from "sonner";

import { api } from "@/lib/api";
import {
  getSearchStrategy,
  getSearchStrategiesDisabled,
  type SearchStrategy,
} from "@/lib/retrieval-config";
import type { SearchResultSort } from "@/lib/search-result-sort";
import { RetrievalStatus } from "@/components/features/retrieval-status";
import { cn } from "@/lib/utils";
import type {
  ActivityItem,
  Citation,
  SearchEvent,
  SearchResponse,
  Source,
} from "@/lib/types";
import { useApp } from "@/components/features/app-shell";
import { useDetailPanel, type DetailTarget } from "@/components/features/detail-panel";
import {
  useSearchWorkspace,
  type SearchContentView,
  type SearchRunIntent,
} from "@/components/features/search/search-provider";
import {
  ActivityTimeline,
  ResultList,
  SearchHistoryList,
  SearchImageStatus,
  SearchImageStrip,
  SearchScanning,
  SearchSummaryCard,
  sectionCitation,
} from "@/components/features/search/search-panel-sections";
import { SearchStrategyControl } from "@/components/features/search-strategy-control";
import { EmptyState } from "@/components/features/empty-state";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { Toggle } from "@/components/ui/toggle";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip";

// 图谱视图较重，按需加载。
const SearchGraph = dynamic(() => import("@/components/features/search-graph"), {
  ssr: false,
  loading: () => <Skeleton className="h-[560px] rounded-lg" />,
});

const PcdSearch = process.env.NEXT_PUBLIC_AIM_PCD === "1"
  ? dynamic(() => import("./pcd-search").then(module => module.PcdSearch), {
      ssr: false,
      loading: () => <Skeleton className="h-72 rounded-lg" />,
    })
  : null;

function mentionTerm(query: string): string | null {
  const at = query.lastIndexOf("@");
  if (at < 0) return null;
  const term = query.slice(at + 1);
  return /\s/.test(term) ? null : term;
}

function removeMentionTerm(query: string): string {
  const at = query.lastIndexOf("@");
  if (at < 0) return query;
  const before = query.slice(0, at).trimEnd();
  return before ? `${before} ` : "";
}

export interface SearchPanelProps {
  active?: boolean;
  initialQuery?: string;
  initialSourceId?: string | null;
  saveInitialExploration?: boolean;
  showCancel?: boolean;
  showGraphView?: boolean;
  showRecentActivity?: boolean;
  showContentSwitcher?: boolean;
  activityInteractive?: boolean;
  onCancel?: () => void;
  onSearchStart?: (query: string) => void;
  onSearchComplete?: (result: SearchResponse) => void;
  onSearchError?: (message: string) => void;
  onSearchCancel?: () => void;
  onActivityClick?: (item: ActivityItem) => void;
  onEventClick?: (event: SearchEvent, result: SearchResponse) => void;
  onCitationClick?: (citation: Citation, result: SearchResponse) => void;
  onImageClick?: (target: DetailTarget) => void;
  className?: string;
}

/** Complete adaptive search surface shared by the main workspace and mini entry. */
export function SearchPanel({
  active = true,
  initialQuery = "",
  initialSourceId,
  saveInitialExploration = false,
  showCancel = false,
  showGraphView = true,
  showRecentActivity = true,
  showContentSwitcher = true,
  activityInteractive = true,
  onCancel,
  onSearchStart,
  onSearchComplete,
  onSearchError,
  onSearchCancel,
  onActivityClick,
  onEventClick,
  onCitationClick,
  onImageClick,
  className,
}: SearchPanelProps) {
  const t = useTranslations("Search");
  const pcd = useTranslations("Pcd");
  const [showPcd, setShowPcd] = React.useState(false);
  const searchStrategies = useTranslations("SearchStrategies");
  const search = useSearchWorkspace();
  const { capabilities } = useApp();
  const { ensureSources, ensureActivity, setScope, setQuery, sources, consumeRecoveredDraft } = search;
  const { open } = useDetailPanel();
  const [mentionOpen, setMentionOpen] = React.useState(false);
  const [mentionIndex, setMentionIndex] = React.useState(0);
  const [uploadingImage, setUploadingImage] = React.useState(false);
  const imageUploadRef = React.useRef<symbol | null>(null);
  const [draggingImage, setDraggingImage] = React.useState(false);
  const dragDepthRef = React.useRef(0);
  const [view, setView] = React.useState<"list" | "graph">("graph");
  const [resultSort, setResultSort] = React.useState<SearchResultSort>("relevance");
  const [compact, setCompact] = React.useState(false);
  const rootRef = React.useRef<HTMLDivElement>(null);
  const inputRef = React.useRef<HTMLInputElement>(null);
  const imageInputRef = React.useRef<HTMLInputElement>(null);
  const hydrationKeyRef = React.useRef<string | null>(null);
  const pendingSeed = React.useRef<{ query: string; sourceId: string | null } | null>(null);
  const missingSource = search.scoped.find((scope) => !search.sources.some((source) => source.id === scope.id));
  const imageSearchEnabled = Boolean(capabilities?.image_embedding_enabled);
  const contentView = search.contentView;
  const changeContentView = search.setContentView;

  const invalidateImageUpload = React.useCallback(() => {
    if (!imageUploadRef.current) return;
    imageUploadRef.current = null;
    setUploadingImage(false);
  }, []);

  const executeSearch = React.useCallback(
    async (options: {
      query?: string;
      topK?: number;
      strategy?: SearchStrategy;
      sourceIds?: string[];
      imageAttachmentId?: string | null;
      saveExploration?: boolean;
      intent?: SearchRunIntent;
    } = {}) => {
      if (missingSource) return null;
      invalidateImageUpload();
      const query = (options.query ?? search.query).trim();
      const imageAttachmentId = options.imageAttachmentId !== undefined
        ? options.imageAttachmentId
        : search.imageAttachment?.id ?? null;
      if (!query && !imageAttachmentId) {
        search.clear();
        return null;
      }
      setMentionOpen(false);
      changeContentView("results");
      onSearchStart?.(query);
      try {
        const result = await search.run(options);
        if (result) onSearchComplete?.(result);
        return result;
      } catch (error) {
        const message = error instanceof Error ? error.message : t("failed");
        if (onSearchError) onSearchError(message);
        else if (options.intent === "load-more") toast.error(message);
        return null;
      }
    },
    [changeContentView, invalidateImageUpload, missingSource, onSearchComplete, onSearchError, onSearchStart, search, t],
  );

  const handleImageFile = React.useCallback(
    async (file: File) => {
      if (!active || !imageSearchEnabled || imageUploadRef.current) return;
      const upload = Symbol();
      imageUploadRef.current = upload;
      setUploadingImage(true);
      try {
        const uploaded = await api.uploadAttachment(file);
        if (imageUploadRef.current !== upload) return;
        search.setImageAttachment({
          id: uploaded.id,
          name: uploaded.name || file.name,
          previewUrl: URL.createObjectURL(file),
        });
        void executeSearch({
          imageAttachmentId: uploaded.id,
          saveExploration: false,
        });
      } catch (error) {
        if (imageUploadRef.current === upload) {
          toast.error(error instanceof Error ? error.message : t("imageUploadFailed"));
        }
      } finally {
        if (imageUploadRef.current === upload) invalidateImageUpload();
      }
    },
    [active, executeSearch, imageSearchEnabled, invalidateImageUpload, search, t],
  );

  const activitySourceIds = React.useMemo(
    () => search.scoped.map((source) => source.id).sort(),
    [search.scoped],
  );
  const activityScopeKey = JSON.stringify(activitySourceIds);
  // An upload starts before search.run owns a request. Revoke its right to
  // start a search when this surface or its source selection goes away.
  React.useLayoutEffect(() => invalidateImageUpload, [
    active, activityScopeKey, imageSearchEnabled, invalidateImageUpload, showPcd,
  ]);
  const scopedActivity = React.useMemo(() => {
    if (!search.activity || activitySourceIds.length === 0) return search.activity;
    const allowed = new Set(activitySourceIds);
    return search.activity.filter((item) => (
      typeof item.source_id === "string" && allowed.has(item.source_id)
    ));
  }, [activitySourceIds, search.activity]);

  React.useLayoutEffect(() => {
    if (!active) return;
    const query = initialQuery.trim();
    const sourceId = initialSourceId?.trim() ?? null;
    const key = JSON.stringify([query, sourceId]);
    const previous = hydrationKeyRef.current;
    if (previous === key) return;
    inputRef.current?.focus();
    hydrationKeyRef.current = key;
    const source = sources.find((entry) => entry.id === sourceId);
    void ensureSources(sourceId !== null && !source);
    // Reconnecting the same workspace must not resubmit a URL query over an edited draft.
    if (previous === null && consumeRecoveredDraft()) return;
    // A second search surface without URL parameters shares the active draft.
    if (!query && sourceId === null && previous === null) return;
    setScope(sourceId !== null ? [{ id: sourceId, name: source?.name ?? (sourceId || "?") }] : []);
    pendingSeed.current = query ? { query, sourceId } : null;
    if (query) setQuery(query);
  }, [active, consumeRecoveredDraft, ensureSources, initialQuery, initialSourceId, setScope, setQuery, sources]);

  React.useEffect(() => {
    if (!active || missingSource) return;
    const seed = pendingSeed.current;
    if (seed && search.query === seed.query && (seed.sourceId === null
      ? activitySourceIds.length === 0
      : activitySourceIds.length === 1 && activitySourceIds[0] === seed.sourceId)) {
      pendingSeed.current = null;
      void executeSearch({ query: seed.query, saveExploration: saveInitialExploration });
    }
  }, [active, activitySourceIds, executeSearch, missingSource, saveInitialExploration, search.query]);

  React.useEffect(() => {
    if (active && showRecentActivity && !missingSource) void ensureActivity(activitySourceIds);
  }, [active, activitySourceIds, ensureActivity, missingSource, showRecentActivity]);

  React.useLayoutEffect(() => {
    const root = rootRef.current;
    if (!root) return;
    const update = () => {
      const next = root.getBoundingClientRect().width < 520;
      setCompact((current) => (current === next ? current : next));
    };
    update();
    // Use the border box: compact mode changes this same node's padding, so
    // observing contentRect would make the 520px breakpoint feed back into
    // itself and oscillate forever when a list scrollbar appears.
    const observer = new ResizeObserver(update);
    observer.observe(root);
    return () => observer.disconnect();
  }, []);

  const term = mentionTerm(search.query);
  const filteredSources = React.useMemo(() => {
    const needle = (term ?? "").trim().toLowerCase();
    return search.sources.filter((source) =>
      !needle || source.name.toLowerCase().includes(needle),
    );
  }, [search.sources, term]);
  React.useEffect(() => {
    if (!mentionOpen) return;
    if (term === null) {
      setMentionOpen(false);
      return;
    }
    setMentionIndex(0);
  }, [mentionOpen, term]);

  const chooseSource = React.useCallback((source: Source | undefined) => {
    if (!source) return;
    pendingSeed.current = null;
    search.toggleSource(source);
    search.setQuery(removeMentionTerm(search.query));
    setMentionOpen(false);
    setMentionIndex(0);
    requestAnimationFrame(() => inputRef.current?.focus());
  }, [search]);

  function changeStrategy(value: SearchStrategy) {
    search.setStrategy(value);
    if (value === search.strategy) return;
    const activeQuery = search.query.trim() || (search.imageAttachment ? "" : search.lastQuery);
    if ((search.result !== null || search.busy) && (activeQuery || search.imageAttachment)) {
      void executeSearch({
        query: activeQuery,
        strategy: value,
        saveExploration: false,
      });
    }
  }

  async function run(e?: React.FormEvent) {
    e?.preventDefault();
    await executeSearch({
      saveExploration: false,
    });
  }

  async function loadMore() {
    if (!search.canLoadMore) return;
    await executeSearch({
      intent: "load-more",
      topK: search.topK + 12,
      saveExploration: false,
    });
  }

  const activeView = showGraphView ? view : "list";
  const graphViewActive = activeView === "graph" && Boolean(search.result?.events.length);
  const citations = React.useMemo(
    () => search.result?.sections.map(sectionCitation) ?? [],
    [search.result],
  );
  const sectionCount = search.result?.sections.length ?? 0;
  const imageCount = search.result?.images?.length ?? 0;
  let resultStatus = "";
  if (search.phase === "loading-more") resultStatus = t("loadingMoreEvidence");
  else if (search.busy && !search.result) resultStatus = t("retrievingEvidence");
  else if (imageCount && !sectionCount) resultStatus = t("imageResults", { count: imageCount });
  else if (search.result && (sectionCount || !search.result.stats.image_error)) {
    resultStatus = t("selectedEvidence", { count: sectionCount + imageCount });
  }
  const currentSortLabel =
    resultSort === "relevance" ? t("sortRelevance") : t("sortTime");
  const nextSortLabel =
    resultSort === "relevance" ? t("sortTime") : t("sortRelevance");
  const sortToggleHint = t("sortToggleHint", {
    current: currentSortLabel,
    next: nextSortLabel,
  });
  const currentViewLabel = activeView === "list" ? t("listView") : t("graphView");
  const nextViewLabel = activeView === "list" ? t("graphView") : t("listView");
  const viewToggleHint = t("viewToggleHint", {
    current: currentViewLabel,
    next: nextViewLabel,
  });

  function openPcd() {
    search.cancel();
    setMentionOpen(false);
    setShowPcd(true);
  }

  if (PcdSearch && showPcd) {
    return (
      <div ref={rootRef} className={cn("h-full min-h-0 overflow-y-auto p-4 sm:p-6", className)}>
        <PcdSearch
          key={activityScopeKey}
          initialIdentifier={search.query}
          scope={search.scoped}
          sources={search.sources}
          onBack={() => setShowPcd(false)}
        />
      </div>
    );
  }

  return (
    <div
      ref={rootRef}
      data-compact={compact || undefined}
      className={cn(
        "flex h-full min-h-0 w-full flex-col overflow-y-auto [scrollbar-gutter:stable]",
        compact ? "gap-3 p-3" : "gap-6 p-6",
        graphViewActive && !search.result?.images?.length && "h-full min-h-0 overflow-hidden",
        className,
      )}
    >
      <form onSubmit={run} className="mx-auto flex w-full max-w-3xl shrink-0 flex-col gap-2">
        <div className="flex w-full items-center gap-2">
          <div className="relative flex-1">
            <div
              onDragEnter={(e) => {
                if (!imageSearchEnabled || !e.dataTransfer.types.includes("Files")) return;
                e.preventDefault();
                dragDepthRef.current += 1;
                setDraggingImage(true);
              }}
              onDragOver={(e) => {
                if (!imageSearchEnabled || !e.dataTransfer.types.includes("Files")) return;
                e.preventDefault();
                e.dataTransfer.dropEffect = "copy";
              }}
              onDragLeave={(e) => {
                if (!imageSearchEnabled || !e.dataTransfer.types.includes("Files")) return;
                e.preventDefault();
                dragDepthRef.current = Math.max(0, dragDepthRef.current - 1);
                if (dragDepthRef.current === 0) setDraggingImage(false);
              }}
              onDrop={(e) => {
                if (!imageSearchEnabled || !e.dataTransfer.types.includes("Files")) return;
                e.preventDefault();
                dragDepthRef.current = 0;
                setDraggingImage(false);
                const imageFile = Array.from(e.dataTransfer.files).find((f) =>
                  f.type.startsWith("image/"),
                );
                if (!imageFile) {
                  toast.error(t("dropImageOnly"));
                  return;
                }
                void handleImageFile(imageFile);
              }}
              className={cn(
                "relative flex min-h-11 items-center gap-1 rounded-lg border border-input bg-card py-1.5 pl-10 pr-2 shadow-soft transition-[border-color,box-shadow]",
                "focus-within:border-ring focus-within:ring-2 focus-within:ring-ring/25",
                draggingImage && "border-dashed border-primary ring-2 ring-primary/25",
              )}
            >
              {draggingImage && (
                <div className="pointer-events-none absolute inset-0 z-10 flex items-center justify-center gap-2 rounded-lg bg-background/85 text-xs font-medium text-primary backdrop-blur-[1px]">
                  <ImagePlus className="size-4" />
                  <span>{t("dropImageHint")}</span>
                </div>
              )}
              <button
                type="submit"
                aria-label={t("search")}
                disabled={Boolean(missingSource) || (!search.query.trim() && !search.imageAttachment) || search.busy || uploadingImage}
                className="absolute left-2 top-1/2 grid size-6 -translate-y-1/2 place-items-center rounded text-muted-foreground outline-none transition-colors hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring disabled:pointer-events-none"
              >
                <SearchIcon className="size-4" />
              </button>
              <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1">
                {search.imageAttachment && (
                  <span className="inline-flex max-w-[min(100%,14rem)] items-center gap-1.5 rounded-md border bg-muted/60 py-0.5 pl-1 pr-1.5 text-xs text-foreground">
                    {/* eslint-disable-next-line @next/next/no-img-element */}
                    <img
                      src={search.imageAttachment.previewUrl}
                      alt={search.imageAttachment.name}
                      className="size-5 shrink-0 rounded-xs object-cover"
                    />
                    <span className="truncate">{search.imageAttachment.name}</span>
                    <button
                      type="button"
                      aria-label={t("removeImage")}
                      onClick={() => {
                        invalidateImageUpload();
                        search.setImageAttachment(null);
                        if (!search.query.trim()) {
                          search.clear();
                        }
                      }}
                      className="rounded-sm text-muted-foreground hover:bg-muted hover:text-foreground"
                    >
                      <X className="size-3" />
                    </button>
                  </span>
                )}
                {search.scoped.map((sc) => (
                  <span
                    key={sc.id}
                    className="inline-flex max-w-[min(100%,12rem)] items-center gap-1 rounded-md bg-primary/10 px-1.5 py-0.5 text-xs font-medium text-primary"
                  >
                    <Library className="size-3 shrink-0" />
                    <span className="truncate">{sc.name}</span>
                    <button
                      type="button"
                      aria-label={t("removeSource", { name: sc.name })}
                      onClick={() => {
                        pendingSeed.current = null;
                        search.removeSource(sc.id);
                      }}
                      className="rounded-sm text-primary/70 hover:bg-primary/15 hover:text-primary"
                    >
                      <X className="size-2.5" />
                    </button>
                  </span>
                ))}
                <input
                  ref={inputRef}
                  type="text"
                  autoFocus={active}
                  value={search.query}
                  onChange={(e) => {
                    const v = e.target.value;
                    const nextMentionOpen = mentionTerm(v) !== null;
                    const cancelledSearch = search.busy && !v.trim();
                    pendingSeed.current = null;
                    search.setQuery(v);
                    if (cancelledSearch) onSearchCancel?.();
                    setMentionOpen(nextMentionOpen);
                  }}
                  onKeyDown={(e) => {
                    if (mentionOpen) {
                      if (e.key === "ArrowDown") {
                        e.preventDefault();
                        setMentionIndex((i) => (filteredSources.length ? (i + 1) % filteredSources.length : 0));
                        return;
                      }
                      if (e.key === "ArrowUp") {
                        e.preventDefault();
                        setMentionIndex((i) =>
                          filteredSources.length ? (i - 1 + filteredSources.length) % filteredSources.length : 0,
                        );
                        return;
                      }
                      if (e.key === "Enter" || e.key === "Tab") {
                        e.preventDefault();
                        chooseSource(filteredSources[mentionIndex]);
                        return;
                      }
                      if (e.key === "Escape") {
                        e.preventDefault();
                        setMentionOpen(false);
                        return;
                      }
                    }
                    if (e.key === "@") {
                      setMentionOpen(true);
                      setMentionIndex(0);
                    }
                  }}
                  onPaste={(e) => {
                    if (!imageSearchEnabled) return;
                    const imageItem = Array.from(e.clipboardData?.items ?? []).find((item) =>
                      item.type.startsWith("image/"),
                    );
                    const file = imageItem?.getAsFile();
                    if (file) {
                      e.preventDefault();
                      void handleImageFile(file);
                    }
                  }}
                  placeholder={
                    search.imageAttachment
                      ? t("imagePlaceholder")
                      : search.scoped.length
                        ? t("continueKeywords")
                        : t("placeholder")
                  }
                  className="min-w-[8ch] flex-1 bg-transparent py-0.5 text-sm outline-none placeholder:text-muted-foreground"
                />
              </div>
              {imageSearchEnabled && (
                <>
                  <input
                    ref={imageInputRef}
                    type="file"
                    accept="image/png,image/jpeg,image/webp,image/gif"
                    className="hidden"
                    onChange={(e) => {
                      const file = e.target.files?.[0];
                      e.target.value = "";
                      if (file) void handleImageFile(file);
                    }}
                  />
                  <Tooltip>
                    <TooltipTrigger asChild>
                      <button
                        type="button"
                        disabled={search.busy || uploadingImage}
                        onClick={() => imageInputRef.current?.click()}
                        aria-label={uploadingImage ? t("uploadingImage") : t("uploadImage")}
                        className="grid size-7 shrink-0 place-items-center rounded-md text-muted-foreground outline-none transition-colors hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50"
                      >
                        <ImagePlus className="size-4" />
                      </button>
                    </TooltipTrigger>
                    <TooltipContent side="bottom">
                      {uploadingImage ? t("uploadingImage") : t("uploadImage")}
                    </TooltipContent>
                  </Tooltip>
                </>
              )}
              {(search.query || search.imageAttachment) && (
                <button
                  type="button"
                  onClick={() => {
                    const cancelledSearch = search.busy;
                    invalidateImageUpload();
                    search.clear();
                    if (cancelledSearch) onSearchCancel?.();
                    setMentionOpen(false);
                    inputRef.current?.focus();
                  }}
                  aria-label={t("clear")}
                  className="grid size-5 shrink-0 place-items-center rounded-full text-muted-foreground outline-none transition-colors hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring"
                >
                  <X className="size-3.5" />
                </button>
              )}
              <SearchStrategyControl
                onPcdSearch={PcdSearch && showContentSwitcher ? openPcd : undefined}
                value={search.strategy}
                defaultValue={search.defaultStrategy}
                onValueChange={changeStrategy}
                disabledMap={getSearchStrategiesDisabled(capabilities, searchStrategies("unsupportedBackend"))}
              />
            </div>
            {mentionOpen && (
              <div className="absolute left-0 top-full z-20 mt-2 w-full">
                <div className="overflow-hidden rounded-lg border bg-card shadow-lift">
                  <div className="border-b px-3 py-2 text-xs font-medium text-muted-foreground">
                    {t("knowledgeScope")}
                  </div>
                  <div className="max-h-64 overflow-y-auto p-1" role="listbox">
                    {filteredSources.length === 0 ? (
                      <p className="px-3 py-5 text-center text-sm text-muted-foreground">{t("noMatchingSources")}</p>
                    ) : (
                      filteredSources.map((s, index) => {
                        const on = search.scoped.some((x) => x.id === s.id);
                        const active = index === mentionIndex;
                        return (
                          <button
                            key={s.id}
                            type="button"
                            role="option"
                            aria-selected={active}
                            onMouseEnter={() => setMentionIndex(index)}
                            onMouseDown={(event) => event.preventDefault()}
                            onClick={() => chooseSource(s)}
                            className={cn(
                              "flex h-9 w-full items-center gap-2 rounded-md px-2 text-left text-sm outline-none transition-colors",
                              active && "bg-muted text-foreground",
                            )}
                          >
                            <Library className="size-3.5 shrink-0 text-muted-foreground" />
                            <span className="min-w-0 flex-1 truncate">{s.name}</span>
                            {on && <span className="text-xs text-muted-foreground">{t("selected")}</span>}
                          </button>
                        );
                      })
                    )}
                  </div>
                </div>
              </div>
            )}
          </div>
          {showCancel && (
            <button
              type="button"
              onClick={() => {
                search.cancel();
                onSearchCancel?.();
                onCancel?.();
              }}
              className="shrink-0 rounded-md px-2 py-1.5 text-sm text-muted-foreground outline-none transition-colors hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring"
            >
              {t("cancel")}
            </button>
          )}
        </div>
        {missingSource && search.sourceStatus !== "loading" && (
          <div role="alert" className="flex items-center gap-2 text-sm text-destructive">
            {t("sourceUnavailable", { name: missingSource.name })}
            <Button type="button" size="sm" variant="outline" onClick={() => void ensureSources(true)}>
              {t("retry")}
            </Button>
          </div>
        )}
      </form>

      {showRecentActivity && showContentSwitcher && (
        <div className="mx-auto flex w-full max-w-3xl flex-wrap items-center gap-2 px-1">
          <ToggleGroup
            type="single"
            variant="outline"
            size="sm"
            value={contentView}
            onValueChange={(value) =>
              value && changeContentView(value as SearchContentView)
            }
            aria-label={t("contentPanelAria")}
          >
            <ToggleGroupItem
              value="history"
              className="gap-1.5 px-3"
              disabled={search.busy}
            >
              <History className="size-3.5" />
              {t("history")}
            </ToggleGroupItem>
            <ToggleGroupItem
              value="activity"
              className="gap-1.5 px-3"
              disabled={search.busy}
            >
              <List className="size-3.5" />
              {t("recentActivity")}
            </ToggleGroupItem>
          </ToggleGroup>
          {PcdSearch && (
            <button
              type="button"
              onClick={openPcd}
              className="inline-flex h-8 items-center gap-1.5 rounded-md border px-3 text-xs font-medium hover:bg-muted"
            >
              <ScanLine className="size-3.5" />
              {pcd("title")}
            </button>
          )}
        </div>
      )}

      {contentView === "results" && search.busy && search.result === null ? (
        <div className="mx-auto w-full max-w-3xl">
          <SearchScanning />
        </div>
      ) : contentView === "results" && search.result !== null ? (
        <div
          className={cn(
            "flex w-full flex-col gap-2",
            activeView === "graph" && search.result.events.length > 0
              ? "mx-auto min-h-0 max-w-[1200px] flex-1"
              : "mx-auto max-w-3xl",
          )}
        >
          <RetrievalStatus stats={search.result.stats} requestedStrategy={search.lastStrategy} />
          <SearchImageStatus error={search.result.stats.image_error} />
          <div className="flex items-center justify-between gap-3 px-1">
            <h2 className="flex items-center gap-2 text-sm font-medium">
              {t("results")}
              <span
                className="inline-flex items-center rounded-md bg-muted px-1.5 py-0.5 text-[11px] font-normal text-muted-foreground"
              >
                {searchStrategies(
                  getSearchStrategy(search.busy ? search.strategy : search.lastStrategy).labelKey,
                )}
              </span>
            </h2>
            <div className="flex items-center gap-3">
              {!compact && <span className="text-xs text-muted-foreground">
                {resultStatus}
              </span>}
              <div className="flex items-center gap-1">
                {activeView === "list" && search.result.events.length > 0 && (
                  <Tooltip>
                    <TooltipTrigger asChild>
                      <Toggle
                        variant="outline"
                        size="sm"
                        pressed={resultSort === "time"}
                        onPressedChange={(pressed) =>
                          setResultSort(pressed ? "time" : "relevance")
                        }
                        aria-label={sortToggleHint}
                      >
                        {resultSort === "time" ? <Clock /> : <Sparkles />}
                      </Toggle>
                    </TooltipTrigger>
                    <TooltipContent side="bottom">{sortToggleHint}</TooltipContent>
                  </Tooltip>
                )}
                {showGraphView && (
                  <Tooltip>
                    <TooltipTrigger asChild>
                      <Toggle
                        variant="outline"
                        size="sm"
                        pressed={activeView === "graph"}
                        onPressedChange={(pressed) =>
                          setView(pressed ? "graph" : "list")
                        }
                        aria-label={viewToggleHint}
                      >
                        {activeView === "graph" ? <Waypoints /> : <List />}
                      </Toggle>
                    </TooltipTrigger>
                    <TooltipContent side="bottom">{viewToggleHint}</TooltipContent>
                  </Tooltip>
                )}
              </div>
            </div>
          </div>
          {(search.summaryStreaming || search.result.summary) && (
            <SearchSummaryCard
              summary={search.result.summary}
              citations={citations}
              compact={compact}
              streaming={search.summaryStreaming}
              containerRef={rootRef}
              onCitationClick={(citation) => {
                if (onCitationClick) {
                  onCitationClick(citation, search.result!);
                  return;
                }
                if (!citation.chunk_id || !citation.source_id) return;
                open({
                  kind: "chunk",
                  sourceId: citation.source_id,
                  chunkId: citation.chunk_id,
                  heading: citation.heading,
                  sourceName: citation.source_name ?? undefined,
                });
              }}
            />
          )}
          {search.error && (
            <div
              role="alert"
              className="flex items-center justify-between gap-3 rounded-lg border border-destructive/25 bg-destructive/[0.04] px-3 py-2 text-xs text-destructive"
            >
              <span className="min-w-0">{t("loadMoreFailed", { error: search.error })}</span>
              {search.canLoadMore && (
                <button
                  type="button"
                  onClick={() => void loadMore()}
                  className="shrink-0 rounded-md border border-destructive/25 px-2 py-1 font-medium outline-none hover:bg-destructive/10 focus-visible:ring-2 focus-visible:ring-ring"
                >
                  {t("retry")}
                </button>
              )}
            </div>
          )}
          {search.result.images && search.result.images.length > 0 && (
            <SearchImageStrip images={search.result.images} compact={compact} onImageClick={onImageClick} />
          )}
          {activeView === "graph" && search.result.events.length > 0 ? (
            <div className="min-h-[360px] flex-1">
              <SearchGraph
                events={search.result.events}
                entities={search.result.entities}
                relations={search.result.relations}
                onOpenEvent={
                  onEventClick
                    ? (event) => onEventClick(event, search.result!)
                    : undefined
                }
              />
            </div>
          ) : (
            <>
              <ResultList
                result={search.result}
                onEventClick={onEventClick}
                onCitationClick={onCitationClick}
                compact={compact}
                sort={resultSort}
              />
              {((search.canLoadMore && !search.error) || (search.busy && search.hasMore)) && (
                <div className="flex justify-center pt-1">
                  <button
                    type="button"
                    onClick={() => void loadMore()}
                    disabled={!search.canLoadMore}
                    className="rounded-full border bg-card px-4 py-1.5 text-xs text-muted-foreground shadow-soft outline-none transition-colors hover:bg-muted hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-50"
                  >
                    {search.busy ? t("loading") : t("showMoreResults")}
                  </button>
                </div>
              )}
            </>
          )}
        </div>
      ) : contentView === "results" && search.error ? (
        <div className="mx-auto w-full max-w-3xl">
          <EmptyState
            icon={SearchIcon}
            title={t("incomplete")}
            description={search.error}
            action={(
              <button
                type="button"
                onClick={() => void run()}
                className="rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground outline-none hover:bg-primary/90 focus-visible:ring-2 focus-visible:ring-ring"
              >
                {t("searchAgain")}
              </button>
            )}
          />
        </div>
      ) : contentView === "history" ? (
        <div className="mx-auto flex w-full max-w-3xl flex-col gap-3">
          <SearchHistoryList
            queries={search.history}
            compact={compact}
            onSelect={(query) => {
              search.setQuery(query);
              void executeSearch({ query, saveExploration: false });
            }}
            onRemove={search.removeHistory}
            onClear={search.clearHistory}
          />
        </div>
      ) : contentView === "activity" && showRecentActivity ? (
        <div className="mx-auto flex w-full max-w-3xl flex-col gap-3">
          <ActivityTimeline
            items={scopedActivity}
            compact={compact}
            interactive={activityInteractive}
            onItemOpen={onActivityClick}
          />
        </div>
      ) : (
        <div className="mx-auto flex w-full max-w-3xl flex-1 items-center justify-center px-6 text-center">
          <div>
            <SearchIcon className="mx-auto size-6 text-muted-foreground/55" />
            <p className="mt-2 text-sm font-medium">{t("startTitle")}</p>
            <p className="mt-1 text-xs leading-5 text-muted-foreground">
              {t("startDescription")}
            </p>
          </div>
        </div>
      )}
    </div>
  );
}
