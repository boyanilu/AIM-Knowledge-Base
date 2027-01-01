"use client";

import { useTranslations } from "next-intl";
import { getSearchStrategy, isSearchStrategy, type SearchStrategy } from "@/lib/retrieval-config";

function record(value: unknown): Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value)
    ? value as Record<string, unknown> : {};
}

function usedFallback(stats: Record<string, unknown>): boolean {
  return stats.fallback_used === true || Boolean(record(stats.ranking).fallback_reason);
}

/** Report coarse ranking even when the search strategy itself did not change. */
export function RetrievalStatus({ stats, requestedStrategy }: {
  stats: Record<string, unknown>;
  requestedStrategy?: SearchStrategy;
}) {
  const t = useTranslations("RetrievalStatus");
  const strategies = useTranslations("SearchStrategies");
  const requested = isSearchStrategy(stats.requested_strategy) ? stats.requested_strategy
    : isSearchStrategy(requestedStrategy) ? requestedStrategy : undefined;
  const effective = isSearchStrategy(stats.effective_strategy) || stats.effective_strategy === "multimodal-vector"
    ? stats.effective_strategy : requested;
  const sources = Object.values(record(stats.source_stats)).map(record);
  const fallback = usedFallback(stats) || sources.some(usedFallback);
  const modes = new Set(sources.filter(source => source.status !== "failed")
    .map(source => source.effective_strategy).filter(isSearchStrategy));
  const partialVector = modes.size > 1 && modes.has("vector");
  const jevFallback = process.env.NEXT_PUBLIC_AIM_JEV !== "0"
    && (requested === "multi_jev" || effective === "multi_jev") && fallback;
  const llmFallback = (requested === "multi" || effective === "multi")
    && Boolean(record(stats.ranking).fallback_reason);
  const partial = stats.partial === true;
  const changed = requested && effective && requested !== effective;
  if (!jevFallback && !llmFallback && !partialVector && !partial && !changed) return null;
  function label(mode: string) {
    return isSearchStrategy(mode) ? strategies(getSearchStrategy(mode).labelKey) : mode;
  }
  const precise = sources.some(source => source.effective_strategy === "multi" && !usedFallback(source));
  const actualModes = (partialVector ? [...modes].sort() : [effective ?? ""])
    .filter(mode => mode !== "multi" || !llmFallback || precise).map(label);
  if (llmFallback) actualModes.push(t("coarse"));
  const actual = jevFallback ? t("coarse") : actualModes.join(" + ");
  return <div role="status" className="flex flex-col gap-1 rounded-md border bg-muted/40 px-3 py-2 text-xs text-muted-foreground">
    {requested && <p>{t("requested", { mode: label(requested) })}{" · "}{t("actual", { mode: actual })}</p>}
    {partialVector && <p>{t("partialVector")}</p>}
    {llmFallback && <p>{t("llmFallback")}</p>}
    {jevFallback && <p>{t("jevFallback")}</p>}
    {partial && <p>{t("partial")}</p>}
  </div>;
}
