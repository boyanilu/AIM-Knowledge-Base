"use client";

import * as React from "react";
import { useLocale, useTranslations } from "next-intl";

import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import { api } from "@/lib/api";
import { formatBytes } from "@/lib/format";
import type { SnapshotDetail } from "@/lib/types";
import { cn } from "@/lib/utils";

const changeColors = {
  added: "text-emerald-700 dark:text-emerald-400",
  changed: "text-blue-700 dark:text-blue-400",
  removed: "text-destructive",
  unchanged: "text-muted-foreground",
};
const PAGE_SIZE = 100;

function ChangedDocuments({ documents, restoring }: {
  documents: SnapshotDetail["documents"];
  restoring: boolean;
}) {
  const t = useTranslations("Snapshots");
  const locale = useLocale();
  const [onlyChanges, setOnlyChanges] = React.useState(restoring);
  const [limit, setLimit] = React.useState(PAGE_SIZE);
  const changes = React.useMemo(() => documents.filter((doc) => doc.change !== "unchanged"), [documents]);
  const counts = React.useMemo(() => {
    const totals = { added: 0, changed: 0, removed: 0, unchanged: 0 };
    for (const doc of changes) totals[doc.change]++;
    return totals;
  }, [changes]);
  const rows = onlyChanges && changes.length ? changes : documents;

  return (
    <div className="space-y-1.5">
      <div className="flex flex-wrap items-center justify-between gap-1.5">
        <p className="font-medium">{changes.length ? t("changes", counts) : t("same")}</p>
        {changes.length > 0 && changes.length < documents.length && (
          <button
            type="button"
            className="shrink-0 text-muted-foreground underline-offset-2 hover:text-foreground hover:underline"
            onClick={() => { setOnlyChanges(!onlyChanges); setLimit(PAGE_SIZE); }}
          >
            {onlyChanges ? t("all") : t("onlyChanges")}
          </button>
        )}
      </div>
      {(!restoring || changes.length > 0) && (
        <ul className="max-h-48 divide-y overflow-y-auto overscroll-contain rounded-md border bg-background px-2.5">
          {rows.slice(0, limit).map((doc) => (
            <li key={doc.id} className="flex items-center gap-2 py-1.5">
              <span className={cn("shrink-0 font-medium", changeColors[doc.change])}>{t(doc.change)}</span>
              <span className="min-w-0 flex-1 break-all">{doc.filename}</span>
              <span className="shrink-0 tabular-nums text-muted-foreground">{formatBytes(doc.size_bytes, locale)}</span>
            </li>
          ))}
          {rows.length > limit && (
            <li className="text-center">
              <Button size="sm" variant="ghost" onClick={() => setLimit(limit + PAGE_SIZE)}>{t("more")}</Button>
            </li>
          )}
        </ul>
      )}
    </div>
  );
}

export function SnapshotComparison({
  sourceId, snapshotId, revision, currentCount, restoring, disabled, onRestore, onCancel, onReload,
}: {
  sourceId: string;
  snapshotId: string;
  revision: number;
  currentCount: number;
  restoring: boolean;
  disabled: boolean;
  onRestore: (revision: number) => void;
  onCancel: () => void;
  onReload: () => void;
}) {
  const t = useTranslations("Snapshots");
  const common = useTranslations("Common");
  const [detail, setDetail] = React.useState<SnapshotDetail | null>(null);
  const [error, setError] = React.useState("");
  const [attempt, retry] = React.useReducer((n: number) => n + 1, 0);
  const panel = React.useRef<HTMLDivElement>(null);

  React.useEffect(() => {
    let cancelled = false;
    setError("");
    setDetail(null);
    api.getSourceSnapshot(sourceId, snapshotId).then(
      (next) => { if (!cancelled) setDetail(next); },
      (reason) => { if (!cancelled) setError(reason instanceof Error ? reason.message : t("loadFailed")); },
    );
    return () => { cancelled = true; };
  }, [sourceId, snapshotId, t, attempt]);

  React.useEffect(() => {
    panel.current?.scrollIntoView?.({ block: "nearest" });
  }, [detail, restoring, error]);

  const stale = detail && detail.revision !== revision;
  return (
    <div ref={panel} className={cn(
      "mt-3 space-y-3 rounded-md border p-3 text-xs leading-5",
      restoring ? "border-amber-500/40 bg-amber-500/5" : "bg-muted/40",
    )}>
      {error || stale ? (
        <div role="alert" className="flex flex-wrap items-center justify-between gap-2">
          <span className="min-w-0 break-words">{error || t("stale")}</span>
          <Button size="sm" variant="outline" onClick={() => { onReload(); retry(); }}>
            {stale ? t("reloadDiff") : t("retry")}
          </Button>
        </div>
      ) : !detail ? (
        <Skeleton className="h-12" role="status" aria-label={common("loading")} />
      ) : (
        <>
          {restoring && (
            <div className="space-y-1">
              <p className="break-words text-sm font-medium">{t("restoreTitle", { name: detail.snapshot.name })}</p>
              <p>{t("replace", { current: currentCount, target: detail.snapshot.document_count })}</p>
              <p className="font-medium text-amber-800 dark:text-amber-300">
                {t("unsaved")}
                {detail.snapshot.requires_rebuild && (
                  <> {t(detail.snapshot.includes_vectors ? "rebuildIncompatible" : "rebuildMissing")}</>
                )}
              </p>
            </div>
          )}
          <ChangedDocuments key={restoring ? "restore" : "compare"} documents={detail.documents} restoring={restoring} />
        </>
      )}
      {restoring && (
        <div className="flex justify-end gap-2">
          <Button size="sm" variant="ghost" onClick={onCancel}>{t("cancel")}</Button>
          <Button
            size="sm"
            disabled={disabled || !detail || !!stale}
            onClick={() => { if (detail && !stale) onRestore(detail.revision); }}
          >
            {t("confirmRestore")}
          </Button>
        </div>
      )}
    </div>
  );
}
