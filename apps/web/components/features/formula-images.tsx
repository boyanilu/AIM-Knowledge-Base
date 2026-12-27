"use client";

import * as React from "react";
import { useTranslations } from "next-intl";
import { ScanLine } from "lucide-react";

import { api, ApiError } from "@/lib/api";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";

interface FormulaProps {
  sourceId: string;
  chunkId: string;
  revision: string;
}

function FormulaCrop({ sourceId, chunkId, revision, index }: FormulaProps & { index: number }) {
  const t = useTranslations("DetailPanel.chunk");
  const [src, setSrc] = React.useState<string>();
  const [error, setError] = React.useState<"unavailable" | "stale">();
  const [attempt, retry] = React.useReducer((value) => value + 1, 0);
  React.useEffect(() => {
    const controller = new AbortController();
    let url: string | undefined;
    setError(undefined);
    setSrc(undefined);
    api.getFormulaImage(sourceId, chunkId, index, revision, controller.signal).then((blob) => {
      if (controller.signal.aborted) return;
      if (!blob.size || !/^image\/(png|jpeg|gif|webp)$/.test(blob.type)) throw new Error("Invalid formula image");
      url = URL.createObjectURL(blob);
      setSrc(url);
    }).catch((cause) => {
      if (!controller.signal.aborted) setError(cause instanceof ApiError && cause.status === 409 ? "stale" : "unavailable");
    });
    return () => {
      controller.abort();
      if (url) URL.revokeObjectURL(url);
    };
  }, [sourceId, chunkId, revision, index, attempt]);

  if (error) return (
    <div role="alert" className="flex items-center justify-between gap-2 text-xs text-muted-foreground">
      {t(error === "stale" ? "formulaStale" : "formulaUnavailable")}
      {error !== "stale" && <Button variant="outline" size="sm" onClick={retry}>{t("retryFormula")}</Button>}
    </div>
  );
  if (!src) return <div role="status" className="flex items-center gap-2 text-xs"><Spinner />{t("loadingFormula")}</div>;
  return (
    <div className="overflow-auto rounded-md border bg-white p-2">
      {/* eslint-disable-next-line @next/next/no-img-element -- private, short-lived object URL */}
      <img src={src} alt={t("formulaAlt", { index })} className="mx-auto max-w-none" onError={() => setError("unavailable")} />
    </div>
  );
}

export function FormulaImages({ labels, ...source }: FormulaProps & { labels: string[] }) {
  const t = useTranslations("DetailPanel.chunk");
  const [index, setIndex] = React.useState(1);
  const [open, setOpen] = React.useState(false);
  if (!labels.length) return null;
  return (
    <div className="mt-2 flex min-w-0 flex-col gap-2">
      <div className="flex flex-wrap items-center gap-2">
        <Button variant="outline" size="sm" aria-expanded={open} onClick={() => setOpen(!open)}>
          <ScanLine className="size-4" />{t(open ? "hideFormula" : "showFormula")}
        </Button>
        {labels.length > 1 && (
          <select
            aria-label={t("selectFormula")}
            className="h-8 min-w-0 max-w-full flex-1 truncate rounded-md border bg-background px-2 text-xs"
            value={index}
            onChange={(e) => setIndex(Number(e.target.value))}
          >
            {labels.map((label, i) => <option key={i} value={i + 1}>{i + 1} · {label}</option>)}
          </select>
        )}
      </div>
      {open && <FormulaCrop key={index} {...source} index={index} />}
    </div>
  );
}
