import { useTranslations } from "next-intl";

import type { Source } from "@/lib/types";
import { cn } from "@/lib/utils";

export function SourceModelNames({ source, currentExtractor, wrap, className }: {
  source: Source;
  currentExtractor?: string;
  wrap?: boolean;
  className?: string;
}) {
  return (
    <ModelNames
      extraction={currentExtractor ?? source.extraction_models}
      embedding={source.embedding_models}
      stacked wrap={wrap} className={className}
    />
  );
}

type EmbeddingModelItem = string | { model: string; dimensions?: number | null };

export function ModelNames({ extraction, embedding, stacked, wrap, className }: {
  extraction?: string | string[] | null;
  embedding?: EmbeddingModelItem | EmbeddingModelItem[] | null;
  stacked?: boolean;
  wrap?: boolean;
  className?: string;
}) {
  const t = useTranslations("ModelNames");
  const formatEmbedding = (item: EmbeddingModelItem) => {
    if (typeof item === "string") return item;
    if (!item.model) return "";
    return item.dimensions
      ? t("withDimensions", { model: item.model, dimensions: item.dimensions })
      : item.model;
  };
  const extractionNames = Array.isArray(extraction)
    ? extraction.filter(Boolean).join(t("separator"))
    : extraction || "";
  const embeddingItems = embedding == null ? [] : Array.isArray(embedding) ? embedding : [embedding];
  const embeddingNames = embeddingItems.map(formatEmbedding).filter(Boolean).join(t("separator"));
  const labels = [
    extractionNames && t("extraction", { names: extractionNames }),
    embeddingNames && t("embedding", { names: embeddingNames }),
  ].filter(Boolean);

  if (!labels.length) return null;
  const label = labels.join(stacked ? "\n" : " · ");
  const overflow = wrap ? "[overflow-wrap:anywhere]" : "truncate";
  return (
    <div
      className={cn("min-w-0 text-[11px] leading-snug text-muted-foreground", !stacked && overflow, className)}
      title={label}
    >
      {stacked ? labels.map(line => <div key={line} className={overflow}>{line}</div>) : label}
    </div>
  );
}
