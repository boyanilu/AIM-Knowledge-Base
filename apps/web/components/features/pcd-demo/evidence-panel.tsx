"use client";

import * as React from "react";
import { BookOpen, ChevronRight, X } from "lucide-react";
import { motion, useReducedMotion } from "motion/react";
import { useTranslations } from "next-intl";
import { cn } from "@/lib/utils";
import { SOURCE, thicknessRange, type GenerateForm } from "./generate-data";

export function EvidencePanel({
  selected,
  form,
  onSelect,
  onClose,
}: {
  selected: string | null;
  form: GenerateForm;
  onSelect: (id: string) => void;
  onClose: () => void;
}) {
  const t = useTranslations("PcdGenerate");
  const reduceMotion = useReducedMotion();
  const closeRef = React.useRef<HTMLButtonElement>(null);
  const scrollRef = React.useRef<HTMLDivElement>(null);
  React.useEffect(() => {
    closeRef.current?.focus({ preventScroll: true });
  }, []);
  React.useEffect(() => {
    const container = scrollRef.current;
    if (!selected || !container) return;
    const target = Array.from(container.querySelectorAll<HTMLElement>("section")).find(
      (section) => section.id === `pcd-evidence-${selected}`,
    );
    if (!target) return;
    // Move only this panel's viewport. scrollIntoView can also scroll the
    // containing workspace while the panel is translated during its entrance.
    const viewport = container.getBoundingClientRect();
    const item = target.getBoundingClientRect();
    const topDelta = item.top - viewport.top;
    const bottomDelta = item.bottom - viewport.bottom;
    let destination = container.scrollTop;
    if (topDelta < 16 || item.height > container.clientHeight - 32) {
      destination += topDelta - 16;
    } else if (bottomDelta > -16) {
      destination += bottomDelta + 16;
    }
    container.scrollTo({ top: Math.max(0, destination), behavior: reduceMotion ? "auto" : "smooth" });
  }, [selected, reduceMotion]);
  React.useEffect(() => {
    const key = (event: KeyboardEvent) => {
      if (event.key === "Escape") onClose();
    };
    document.addEventListener("keydown", key);
    return () => document.removeEventListener("keydown", key);
  }, [onClose]);
  return (
    <motion.aside
      initial={{ x: reduceMotion ? 0 : 340, opacity: 0 }}
      animate={{ x: 0, opacity: 1 }}
      exit={{ x: reduceMotion ? 0 : 340, opacity: 0 }}
      transition={{ duration: reduceMotion ? 0 : 0.25 }}
      aria-label={t("evidenceTitle")}
      className="absolute inset-y-0 right-0 z-20 flex w-[340px] max-w-full flex-col border-l border-slate-200 dark:border-slate-700 bg-card shadow-[-8px_0_30px_rgba(15,23,42,0.06)]"
    >
      <div className="flex shrink-0 items-start gap-2 border-b border-slate-100 dark:border-slate-800 p-4">
        <BookOpen className="mt-0.5 size-4 text-blue-600 dark:text-blue-400" />
        <div className="min-w-0 flex-1">
          <h3 className="text-sm font-semibold text-slate-800 dark:text-slate-100">{t("evidenceTitle")}</h3>
          <p className="select-all break-words mt-1 text-[11px] leading-relaxed text-slate-500 dark:text-slate-400">
            {SOURCE.form.docNo}
          </p>
        </div>
        <button
          ref={closeRef}
          type="button"
          onClick={onClose}
          aria-label={t("closeEvidence")}
          className="rounded-md p-1 text-slate-500 dark:text-slate-400 transition hover:bg-muted hover:text-foreground"
        >
          <X className="size-4" />
        </button>
      </div>
      <div ref={scrollRef} className="min-h-0 flex-1 space-y-3 overflow-y-auto p-4">
        {SOURCE.evidence.map((item) => (
          <section
            id={`pcd-evidence-${item.id}`}
            key={item.id}
            className={cn(
              "rounded-xl border border-slate-200 dark:border-slate-700 p-4 transition-colors",
              selected === item.id &&
                "border-blue-300 bg-blue-50/40 dark:bg-blue-950/50 ring-1 ring-blue-100 dark:ring-blue-900",
            )}
          >
            <button type="button" onClick={() => onSelect(item.id)} className="flex w-full items-start gap-2 text-left">
              <span className="flex size-6 shrink-0 items-center justify-center rounded-md bg-slate-100 dark:bg-slate-800 font-mono text-[10px] text-slate-500 dark:text-slate-400">
                {item.number}
              </span>
              <div className="min-w-0 flex-1">
                <p className="text-xs font-semibold leading-relaxed text-slate-700 dark:text-slate-200">{item.title}</p>
                <p
                  className={cn(
                    "mt-1 text-[10px]",
                    item.id === "hole" ? "text-amber-600 dark:text-amber-400" : "text-blue-600 dark:text-blue-400",
                  )}
                >
                  {item.kind}
                </p>
              </div>
              <ChevronRight className="mt-1 size-3 text-slate-500 dark:text-slate-400" />
            </button>
            <p className="mt-3 text-[10px] leading-relaxed text-slate-500 dark:text-slate-400">{item.location}</p>
            <blockquote className="mt-2 border-l-2 border-blue-200 dark:border-blue-900 pl-3 text-xs leading-6 text-slate-600 dark:text-slate-300">
              {item.quote}
            </blockquote>
            {item.id === "calculation" && (
              <p className="mt-2 text-xs leading-relaxed text-blue-700 dark:text-blue-300">
                {t("calculatedRows", { count: form.conditions.length, range: thicknessRange(form.conditions) })}
              </p>
            )}
            <p className="mt-3 text-[10px] leading-5 text-slate-500 dark:text-slate-400">
              <span className="font-medium">{t("scope")} · </span>
              {item.scope}
            </p>
          </section>
        ))}
      </div>
    </motion.aside>
  );
}
