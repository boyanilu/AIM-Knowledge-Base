"use client";

import { useState } from "react";
import { useTranslations } from "next-intl";
import { ArrowLeft, ExternalLink, FileText } from "lucide-react";
import { Button } from "@/components/ui/button";
import { PREVIOUS_PDF, SAMPLE_PDF } from "./inspection-data";

export function SourceFilePreview({ onClose }: { onClose: () => void }) {
  const t = useTranslations("PcdInspection");
  const [file, setFile] = useState(SAMPLE_PDF);
  const url = `/pcd/${file}`;

  return (
    <div className="flex h-full min-h-[420px] min-w-0 flex-col overflow-hidden bg-white dark:bg-slate-900 lg:min-h-0">
      <div className="flex shrink-0 flex-wrap items-center justify-between gap-3 border-b border-slate-200 px-5 py-3 dark:border-slate-700">
        <div className="flex min-w-0 items-center gap-2">
          <FileText className="size-4 shrink-0 text-blue-500" />
          <div className="min-w-0">
            <p className="text-xs font-semibold text-slate-700 dark:text-slate-200">{t("previewTitle")}</p>
            <p className="max-w-full break-words text-[11px] text-slate-500 dark:text-slate-400">{file}</p>
          </div>
        </div>
        <div className="flex gap-1 rounded-lg bg-muted p-1" role="group" aria-label={t("previewRevision")}>
          {[SAMPLE_PDF, PREVIOUS_PDF].map((pdf) => (
            <Button
              key={pdf}
              size="sm"
              variant={file === pdf ? "outline" : "ghost"}
              aria-pressed={file === pdf}
              onClick={() => setFile(pdf)}
            >
              {t(pdf === SAMPLE_PDF ? "currentRevision" : "previousRevision")}
            </Button>
          ))}
        </div>
        <div className="flex flex-wrap gap-2">
          <Button size="sm" variant="ghost" asChild>
            <a href={url} target="_blank" rel="noopener noreferrer">
              <ExternalLink />
              {t("openNewTab")}
            </a>
          </Button>
          <Button size="sm" variant="outline" onClick={onClose}>
            <ArrowLeft />
            {t("backToReport")}
          </Button>
        </div>
      </div>
      <iframe title={t("pdfAria", { file })} src={url} className="min-h-0 w-full flex-1 border-0" />
      <p className="shrink-0 border-t px-5 py-2 text-[10px] text-slate-400">{t("pdfFallback")}</p>
    </div>
  );
}
