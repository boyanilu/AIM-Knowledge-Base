"use client";

import * as React from "react";
import { useTranslations } from "next-intl";
import { AnimatePresence, motion, useReducedMotion } from "motion/react";
import {
  ArrowRight,
  BookOpen,
  CheckCheck,
  ChevronDown,
  CircleCheck,
  FileText,
  Layers3,
  Loader2,
  Pause,
  Play,
  Plus,
  RotateCcw,
  ShieldCheck,
  Sparkles,
  Trash2,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { cn } from "@/lib/utils";
import {
  blankCondition,
  conditionTotal,
  createBlank,
  createSample,
  matchesCase,
  positiveNumber,
  PROCESS_FIELDS,
  SOURCE,
  thicknessText,
  validateForm,
  type Condition,
  type GenerateForm,
  type TextField,
} from "./generate-data";
import { EvidencePanel } from "./evidence-panel";
import { PcdDocumentTable } from "./pcd-document-table";
import { ProcessTimeline } from "./process-timeline";
import { useDemoProcess } from "./use-demo-process";

const inputClass =
  "h-9 w-full min-w-0 rounded-md border border-slate-200 dark:border-slate-700 bg-card px-2.5 text-xs text-slate-700 dark:text-slate-200 outline-none transition placeholder:text-slate-400 dark:placeholder:text-slate-500 focus:border-blue-400 focus:ring-2 focus:ring-blue-50 dark:focus:ring-blue-950 disabled:bg-muted disabled:text-muted-foreground";

export function GenerateWorkbench() {
  const t = useTranslations("PcdGenerate");
  const reducedMotion = useReducedMotion();
  const stages = React.useMemo(
    () => ([1, 2, 3, 4, 5] as const).map((index) => ({ title: t(`stage${index}`), detail: t(`detail${index}`) })),
    [t],
  );
  const process = useDemoProcess({ stages, durationMs: 8_000 });
  const [form, setForm] = React.useState<GenerateForm>(createBlank);
  const [snapshot, setSnapshot] = React.useState<GenerateForm | null>(null);
  const [validation, setValidation] = React.useState<ReturnType<typeof validateForm>>(null);
  const [evidenceOpen, setEvidenceOpen] = React.useState(false);
  const [selectedEvidence, setSelectedEvidence] = React.useState<string | null>(null);
  const evidenceButton = React.useRef<HTMLButtonElement>(null);
  const formRef = React.useRef<HTMLFormElement>(null);
  const conditionCounter = React.useRef(0);
  const locked = process.status === "running" || process.status === "paused";
  const completed = process.status === "complete" && snapshot !== null;
  const stale = completed && JSON.stringify(form) !== JSON.stringify(snapshot);

  const setField = (field: TextField, value: string) => {
    setForm((previous) => ({ ...previous, [field]: value }));
    setValidation(null);
  };
  const setCondition = (index: number, field: keyof Condition, value: string) => {
    setForm((previous) => ({
      ...previous,
      conditions: previous.conditions.map((condition, itemIndex) =>
        itemIndex === index ? { ...condition, [field]: value } : condition,
      ),
    }));
    setValidation(null);
  };
  const reset = () => {
    process.reset();
    setForm(createBlank());
    setSnapshot(null);
    setValidation(null);
    setEvidenceOpen(false);
    setSelectedEvidence(null);
  };
  const closeEvidence = React.useCallback(() => {
    setEvidenceOpen(false);
    evidenceButton.current?.focus();
  }, []);
  const begin = (event: React.FormEvent) => {
    event.preventDefault();
    if (locked) return;
    const error = validateForm(form);
    if (error) {
      setValidation(error);
      const input = formRef.current?.querySelector<HTMLInputElement>(`[name="${error.field}"]`);
      let parent: HTMLElement | null = input?.parentElement ?? null;
      while (parent) {
        if (parent instanceof HTMLDetailsElement) parent.open = true;
        parent = parent.parentElement;
      }
      input?.focus();
      input?.scrollIntoView({ block: "nearest", behavior: reducedMotion ? "instant" : "smooth" });
      return;
    }
    setValidation(null);
    setSnapshot(structuredClone(form));
    setEvidenceOpen(false);
    setSelectedEvidence(null);
    process.start();
  };
  const field = (name: TextField, type = "text", unit?: string) => (
    <label className="block space-y-1.5" key={name}>
      <span className="text-[11px] font-medium text-slate-500 dark:text-slate-400">
        {t(`fields.${name}`)}
        {unit ? ` / ${unit}` : ""}
      </span>
      <input
        name={name}
        type={type}
        step={type === "number" ? "any" : undefined}
        min={type === "number" ? "0.001" : undefined}
        value={form[name]}
        onChange={(event) => setField(name, event.target.value)}
        aria-invalid={validation?.field === name || undefined}
        className={cn(inputClass, validation?.field === name && "border-red-400 ring-2 ring-red-50")}
        placeholder={t("inputHint")}
      />
    </label>
  );
  const group = (title: string, children: React.ReactNode, open = false) => (
    <details open={open || undefined} className="group border-b border-slate-100 dark:border-slate-800 px-5 py-4">
      <summary className="flex cursor-pointer list-none items-center justify-between text-xs font-semibold text-slate-700 dark:text-slate-200 [&::-webkit-details-marker]:hidden">
        {title}
        <ChevronDown className="size-3.5 text-slate-500 dark:text-slate-400 transition-transform group-open:rotate-180" />
      </summary>
      <div className="mt-4 space-y-3">{children}</div>
    </details>
  );

  return (
    <div className="grid h-full min-h-0 grid-cols-1 gap-4 overflow-auto lg:grid-cols-[320px_minmax(0,1fr)] lg:overflow-hidden">
      <form
        ref={formRef}
        onSubmit={begin}
        noValidate
        className="flex min-h-[650px] min-w-0 flex-col overflow-hidden rounded-xl border border-slate-200 dark:border-slate-700 bg-card shadow-sm [container-type:size] lg:min-h-0"
      >
        <div className="min-h-0 flex-1 overflow-y-auto">
          <div className="border-b border-slate-100 dark:border-slate-800 px-5 pb-4 pt-5">
            <div className="flex items-center gap-2.5">
              <span className="flex size-8 items-center justify-center rounded-lg bg-blue-50 dark:bg-blue-950 text-blue-600 dark:text-blue-400">
                <Layers3 className="size-4" />
              </span>
              <div>
                <h2 className="text-sm font-semibold text-slate-800 dark:text-slate-100">{t("parameters")}</h2>
                <p className="mt-0.5 text-[10px] text-slate-500 dark:text-slate-400">{t("parameterHint")}</p>
              </div>
            </div>
            <Button
              type="button"
              variant="outline"
              disabled={locked}
              className="mt-4 w-full border-blue-200 dark:border-blue-900 bg-blue-50/50 dark:bg-blue-950/50 text-xs text-blue-700 dark:text-blue-300 hover:border-blue-300 hover:bg-blue-50 dark:hover:bg-blue-950"
              onClick={() => {
                setForm(createSample());
                setValidation(null);
              }}
            >
              <Sparkles className="size-3.5" />
              {t("loadSample")}
              <ArrowRight className="ml-auto size-3.5" />
            </Button>
            <p className="mt-2 text-center text-[10px] text-slate-500 dark:text-slate-400">
              <span className="select-all break-words mb-0.5 block text-[11px] font-medium text-slate-700 dark:text-slate-200">
                {SOURCE.form.docNo}
              </span>
              {t("sampleName", {
                model: SOURCE.form.model,
                fastener: SOURCE.form.fastener,
                count: SOURCE.thicknesses.length,
              })}
            </p>
          </div>
          <fieldset disabled={locked} className="min-w-0">
            {group(
              t("baseTitle"),
              <>
                <div className="grid grid-cols-2 gap-3">
                  {field("model")}
                  {field("version")}
                </div>
                {field("docNo")}
                {field("part")}
                {field("fastener")}
                <label className="block space-y-1.5">
                  <span className="text-[11px] font-medium text-slate-500 dark:text-slate-400">
                    {t("fields.drawings")}
                  </span>
                  <textarea
                    name="drawings"
                    rows={3}
                    value={form.drawings}
                    onChange={(event) => setField("drawings", event.target.value)}
                    className={cn(
                      inputClass,
                      "h-auto resize-y py-2",
                      validation?.field === "drawings" && "border-red-400",
                    )}
                    placeholder={t("inputHint")}
                  />
                </label>
                {field("date", "date")}
              </>,
              true,
            )}
            {group(
              t("conditionsTitle"),
              <>
                <div className="flex items-center justify-between">
                  <span className="rounded bg-slate-100 dark:bg-slate-800 px-2 py-1 font-mono text-[10px] text-slate-500 dark:text-slate-400">
                    {t("conditionsCount", { count: form.conditions.length })}
                  </span>
                  <button
                    type="button"
                    disabled={locked}
                    onClick={() => {
                      conditionCounter.current++;
                      setForm((previous) => ({
                        ...previous,
                        conditions: [...previous.conditions, blankCondition(`added-${conditionCounter.current}`)],
                      }));
                    }}
                    className="flex items-center gap-1 text-[11px] font-medium text-blue-600 dark:text-blue-400 hover:text-blue-800 dark:hover:text-blue-200"
                  >
                    <Plus className="size-3" />
                    {t("addCondition")}
                  </button>
                </div>
                {form.conditions.map((condition, index) => (
                  <details
                    key={condition.id}
                    open={index === 0 || undefined}
                    className="rounded-lg border border-slate-200 dark:border-slate-700 bg-slate-50/40 dark:bg-slate-900/50 p-3"
                  >
                    <summary className="flex cursor-pointer list-none items-center gap-2 text-[11px] font-medium text-slate-600 dark:text-slate-300 [&::-webkit-details-marker]:hidden">
                      <span className="flex size-5 items-center justify-center rounded bg-card font-mono text-[10px] text-slate-500 dark:text-slate-400 ring-1 ring-slate-200 dark:ring-slate-700">
                        {String(index + 1).padStart(2, "0")}
                      </span>
                      {t("conditionTitle", { number: index + 1 })}
                      <span className="ml-auto font-mono text-[10px] text-slate-500 dark:text-slate-400">
                        {positiveNumber(condition.entryThickness) && positiveNumber(condition.exitThickness)
                          ? `${thicknessText(conditionTotal(condition))} mm`
                          : "—"}
                      </span>
                      <ChevronDown className="size-3 text-slate-500 dark:text-slate-400" />
                    </summary>
                    <div className="mt-3 space-y-3">
                      {(["entry", "exit"] as const).map((side) => (
                        <div key={side}>
                          <p className="mb-1.5 text-[10px] font-medium text-blue-600 dark:text-blue-400">{t(side)}</p>
                          <div className="grid grid-cols-[minmax(0,1fr)_80px] gap-2">
                            <label className="space-y-1 text-[10px] text-slate-500 dark:text-slate-400">
                              <span>{t("material")}</span>
                              <input
                                name={`condition-${index}-${side}Material`}
                                aria-label={`${t("conditionTitle", { number: index + 1 })} ${t(side)} ${t("material")}`}
                                className={cn(
                                  inputClass,
                                  "h-8 !px-2 !text-[11px]",
                                  validation?.field === `condition-${index}-${side}Material` && "border-red-400",
                                )}
                                value={condition[`${side}Material`]}
                                onChange={(event) => setCondition(index, `${side}Material`, event.target.value)}
                              />
                            </label>
                            <label className="space-y-1 text-[10px] text-slate-500 dark:text-slate-400">
                              <span>{t("thickness")}</span>
                              <input
                                type="number"
                                min="0.001"
                                step="any"
                                name={`condition-${index}-${side}Thickness`}
                                aria-label={`${t("conditionTitle", { number: index + 1 })} ${t(side)} ${t("thickness")}`}
                                className={cn(
                                  inputClass,
                                  "h-8 !px-2 !text-[11px]",
                                  validation?.field === `condition-${index}-${side}Thickness` && "border-red-400",
                                )}
                                value={condition[`${side}Thickness`]}
                                onChange={(event) => setCondition(index, `${side}Thickness`, event.target.value)}
                              />
                            </label>
                          </div>
                        </div>
                      ))}
                      <div className="flex items-center justify-end">
                        <button
                          type="button"
                          aria-label={t("removeCondition", { number: index + 1 })}
                          disabled={form.conditions.length === 1 || locked}
                          onClick={() =>
                            setForm((previous) => ({
                              ...previous,
                              conditions: previous.conditions.filter((item) => item.id !== condition.id),
                            }))
                          }
                          className="rounded p-1 text-slate-500 dark:text-slate-400 transition hover:bg-red-50 hover:text-red-600 disabled:opacity-30"
                        >
                          <Trash2 className="size-3" />
                        </button>
                      </div>
                    </div>
                  </details>
                ))}
              </>,
              true,
            )}
            {group(
              t("scopeTitle"),
              <div className="grid grid-cols-2 gap-3">
                {field("theoryMin", "number")}
                {field("theoryMax", "number")}
                {field("couponEntry", "number")}
                {field("couponExit", "number")}
              </div>,
            )}
            {group(
              t("advancedTitle"),
              <>
                {field("equipmentLocation")}
                {field("equipmentId")}
                {field("tool")}
                {field("toolLife", "number")}
                {field("gun")}
                {field("hammerDie")}
                {field("supportDie")}
                <div className="grid grid-cols-2 gap-3">
                  {PROCESS_FIELDS.map((item) => field(item.field, "number", item.unit))}
                </div>
              </>,
            )}
            <div className="px-5 py-4">
              <p className="text-[10px] font-medium uppercase tracking-wider text-slate-500 dark:text-slate-400">
                {t("baseline")}
              </p>
              <p className="select-all break-words mt-1 text-[10px] leading-relaxed text-slate-500 dark:text-slate-400">
                {SOURCE.form.docNo}
              </p>
            </div>
          </fieldset>
        </div>
        {process.status !== "idle" && (
          <div className="max-h-[55%] shrink-0 overflow-y-auto border-t border-slate-100 dark:border-slate-800 px-5 py-4">
            <ProcessTimeline process={process} stages={stages} />
          </div>
        )}
        <div className="shrink-0 border-t border-slate-100 dark:border-slate-800 bg-card p-4">
          {validation && (
            <p role="alert" className="mb-3 rounded-md bg-red-50 px-3 py-2 text-[11px] text-red-600">
              {t(validation.code)}
            </p>
          )}
          <div className="flex gap-2">
            {locked ? (
              <Button
                type="button"
                onClick={process.status === "paused" ? process.resume : process.pause}
                className="flex-1 bg-blue-600 text-white hover:bg-blue-700"
              >
                {process.status === "paused" ? <Play /> : <Pause />}
                {t(process.status === "paused" ? "resume" : "pause")}
              </Button>
            ) : (
              <Button
                type="submit"
                className="flex-1 bg-blue-600 text-xs text-white shadow-sm hover:bg-blue-700 active:scale-[0.99]"
              >
                <Sparkles />
                {t(completed ? "regenerate" : "generate")}
              </Button>
            )}
            <Button
              type="button"
              variant="outline"
              size="icon"
              aria-label={t("reset")}
              title={t("reset")}
              onClick={reset}
            >
              <RotateCcw className="size-3.5" />
            </Button>
          </div>
        </div>
      </form>

      <section className="relative flex min-h-[500px] min-w-0 flex-col overflow-hidden rounded-xl border border-slate-200 dark:border-slate-700 bg-slate-50/70 dark:bg-slate-900/50 shadow-sm lg:min-h-0">
        <div className="flex min-h-14 shrink-0 items-center gap-2 border-b border-slate-200 dark:border-slate-700 bg-card px-5">
          <FileText className="size-4 text-slate-500 dark:text-slate-400" />
          <h2 className="text-xs font-semibold text-slate-700 dark:text-slate-200">{t("result")}</h2>
          {completed && (
            <span className="ml-1 hidden rounded bg-emerald-50 px-1.5 py-0.5 text-[10px] text-emerald-700 xl:inline">
              {t("ready")}
            </span>
          )}
          <Button
            ref={evidenceButton}
            type="button"
            size="sm"
            variant="outline"
            disabled={!completed}
            onClick={() => setEvidenceOpen((open) => !open)}
            aria-expanded={evidenceOpen}
            className="ml-auto h-7 gap-1.5 text-[11px]"
          >
            <BookOpen className="!size-3.5" />
            {t("evidence")}
            {completed && (
              <span className="rounded bg-slate-100 dark:bg-slate-800 px-1 font-mono text-[9px] text-slate-500 dark:text-slate-400">
                {SOURCE.evidence.length}
              </span>
            )}
          </Button>
        </div>
        <div
          className={cn(
            "relative min-h-0 flex-1 overflow-auto transition-[padding] duration-300",
            evidenceOpen && "2xl:pr-[340px]",
          )}
        >
          {completed ? (
            <motion.div
              key="document"
              initial={{ opacity: 0, y: reducedMotion ? 0 : 10 }}
              animate={{ opacity: 1, y: 0 }}
              className="p-5 lg:p-7"
            >
              {stale && (
                <p
                  role="status"
                  className="mb-4 rounded-md border border-amber-200 bg-amber-50 px-3 py-2 text-xs text-amber-700"
                >
                  {t("stale")}
                </p>
              )}
              {!matchesCase(snapshot) && (
                <p className="mb-4 rounded-md border border-amber-200 bg-amber-50 px-3 py-2 text-xs leading-relaxed text-amber-700">
                  {t("outOfScope")}
                </p>
              )}
              <PcdDocumentTable
                form={snapshot}
                selectedEvidence={selectedEvidence}
                onEvidence={(id) => {
                  setSelectedEvidence(id);
                  setEvidenceOpen(true);
                }}
              />
            </motion.div>
          ) : (
            <div className="flex h-full min-h-max flex-col items-center justify-center px-8 py-10">
              <div className="relative mb-7 flex size-16 shrink-0 items-center justify-center rounded-2xl border border-blue-100 dark:border-blue-900 bg-card text-blue-600 dark:text-blue-400 shadow-[0_8px_30px_rgba(37,99,235,0.07)]">
                {locked ? (
                  <Loader2
                    className={cn("size-7", process.status === "running" && "animate-spin motion-reduce:animate-none")}
                  />
                ) : (
                  <FileText className="size-7" />
                )}
                <span className="absolute -bottom-1 -right-1 rounded-full border-4 border-slate-50 dark:border-slate-900 bg-blue-600 p-1 text-white">
                  <Sparkles className="size-3" />
                </span>
              </div>
              <h3 className="text-center text-lg font-medium tracking-tight text-slate-700 dark:text-slate-200">
                {t(locked ? "processingTitle" : "emptyTitle")}
              </h3>
              <p className="mt-3 max-w-md text-center text-xs leading-6 text-slate-500 dark:text-slate-400">
                {locked ? t("processingHint") : t("emptyHint", { count: SOURCE.thicknesses.length })}
              </p>
              <div className="relative mt-8 w-full max-w-[470px] rounded-lg border border-slate-200 dark:border-slate-700 bg-card px-7 pb-8 pt-6 shadow-[0_12px_36px_rgba(15,23,42,0.04)]">
                <div className="mb-5 flex items-center justify-between border-b border-slate-100 dark:border-slate-800 pb-3">
                  <span className="font-mono text-[8px] tracking-[0.15em] text-slate-400 dark:text-slate-500">
                    {t("emptyLabel")}
                  </span>
                  <span className="flex gap-1">
                    {[0, 1, 2].map((item) => (
                      <i key={item} className="size-1 rounded-full bg-slate-200" />
                    ))}
                  </span>
                </div>
                {(
                  [
                    { label: "emptyConditions", icon: Layers3 },
                    { label: "emptyQuality", icon: ShieldCheck },
                    { label: "emptyProcess", icon: CheckCheck },
                    { label: "emptySources", icon: BookOpen },
                  ] as const
                ).map(({ label, icon: Icon }, index) => (
                  <div
                    key={label}
                    className="flex items-center gap-3 border-b border-slate-100 dark:border-slate-800 py-3 last:border-b-0"
                  >
                    <span
                      className={cn(
                        "flex size-6 items-center justify-center rounded-md bg-slate-50 dark:bg-slate-900 text-slate-400 dark:text-slate-500",
                        locked && process.stageIndex > index && "bg-blue-50 dark:bg-blue-950 text-blue-500",
                      )}
                    >
                      <Icon className="size-3" />
                    </span>
                    <span className="w-20 text-[10px] text-slate-500 dark:text-slate-400">{t(label)}</span>
                    <span
                      className={cn(
                        "h-1.5 flex-1 rounded-full bg-slate-100 dark:bg-slate-800",
                        locked && process.status === "running" && "animate-pulse motion-reduce:animate-none",
                      )}
                    />
                    {locked && process.stageIndex > index && <CircleCheck className="size-3 text-emerald-500" />}
                  </div>
                ))}
                {locked && (
                  <div className="absolute inset-x-0 bottom-0 h-1 overflow-hidden rounded-b-lg bg-blue-50 dark:bg-blue-950">
                    <div
                      className="h-full bg-blue-500 transition-[width] duration-200"
                      style={{ width: `${process.progress}%` }}
                    />
                  </div>
                )}
              </div>
            </div>
          )}
        </div>
        <AnimatePresence>
          {evidenceOpen && completed && (
            <EvidencePanel
              selected={selectedEvidence}
              form={snapshot}
              onSelect={setSelectedEvidence}
              onClose={closeEvidence}
            />
          )}
        </AnimatePresence>
      </section>
    </div>
  );
}
