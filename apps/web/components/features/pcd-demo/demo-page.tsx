"use client";

import { FilePlus2, ScanLine } from "lucide-react";
import { useTranslations } from "next-intl";

export function DemoPage({ kind, children }: { kind: "generate" | "inspection"; children: React.ReactNode }) {
  const t = useTranslations("PcdDemo");
  const Icon = kind === "generate" ? FilePlus2 : ScanLine;

  return (
    <section
      className="flex h-full min-h-0 flex-col overflow-hidden bg-slate-50/70 dark:bg-background"
      aria-label={t(kind)}
    >
      <div className="flex shrink-0 items-center justify-between gap-4 border-b bg-background px-5 py-4 xl:px-7">
        <div className="flex min-w-0 items-center gap-3">
          <div className="flex size-10 shrink-0 items-center justify-center rounded-xl border border-blue-100 bg-blue-50 text-blue-600 dark:border-blue-900 dark:bg-blue-950">
            <Icon className="size-5" strokeWidth={1.7} />
          </div>
          <div className="min-w-0">
            <div className="flex items-center gap-2.5">
              <h1 className="text-xl font-semibold tracking-tight">{t(kind)}</h1>
            </div>
            <p className="mt-1 text-xs leading-relaxed text-muted-foreground">{t(`${kind}Description`)}</p>
          </div>
        </div>
        <div className="hidden shrink-0 items-center gap-2 text-[11px] text-muted-foreground xl:flex">
          <span className="size-1.5 rounded-full bg-emerald-500" />
          {t("reference")}
        </div>
      </div>
      <div className="min-h-0 flex-1 p-4 xl:p-5">{children}</div>
    </section>
  );
}
