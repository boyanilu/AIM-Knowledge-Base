"use client";

import { useTranslations } from "next-intl";
import { cn } from "@/lib/utils";
import {
  conditionTotal,
  couponRange,
  matchesCase,
  matchesToolCase,
  PROCESS_FIELDS,
  SOURCE,
  thicknessRange,
  thicknessText,
  type GenerateForm,
} from "./generate-data";

type Props = { form: GenerateForm; selectedEvidence: string | null; onEvidence: (id: string) => void };

export function PcdDocumentTable({ form, selectedEvidence, onEvidence }: Props) {
  const t = useTranslations("PcdGenerate");
  const matched = matchesCase(form);
  const pending = t("pending");
  const value = (text: string) => text.trim() || pending;
  const derived = (text: string) => (matched ? value(text) : pending);
  const toolMatched = matchesToolCase(form);
  const toolDerived = (text: string) => (toolMatched ? value(text) : pending);
  const evidence = (id: string) => {
    const item = SOURCE.evidence.find((entry) => entry.id === id)!;
    return (
      <button
        type="button"
        onClick={() => onEvidence(id)}
        aria-label={t("openEvidence", { number: item.number })}
        className="ml-1 inline-flex size-5 select-none items-center justify-center rounded bg-blue-50 align-middle font-sans text-[10px] font-medium text-blue-600 transition hover:bg-blue-100 focus-visible:outline focus-visible:outline-blue-500"
      >
        {item.number}
      </button>
    );
  };
  const highlight = (id: string) => cn("transition-colors", selectedEvidence === id && "bg-blue-50/80");
  const section = (key: "sectionBase" | "sectionQuality" | "sectionProcess" | "sectionNotes" | "sectionTool") => (
    <tr>
      <th
        colSpan={8}
        className="!bg-slate-100 !py-2 !text-left !font-sans !text-[11px] !font-semibold !tracking-wide !text-slate-600"
      >
        {t(key)}
      </th>
    </tr>
  );
  const coupon = matched && form.couponEntry && form.couponExit ? couponRange(form) : null;
  return (
    <article className="mx-auto w-full min-w-[620px] max-w-[1020px] bg-white px-7 py-7 text-slate-800 shadow-[0_2px_18px_rgba(15,23,42,0.05)] ring-1 ring-slate-200 md:px-9">
      <div className="mb-5 flex items-start justify-between gap-4 border-b-2 border-slate-800 pb-5">
        <div>
          <p className="mb-1 text-[10px] font-medium tracking-[0.2em] text-slate-400">PRODUCTION CONTROL DOCUMENT</p>
          <h2 className="text-xl font-semibold tracking-wide">{t("sheet")}</h2>
          <p className="select-all break-words mt-2 font-mono text-xs text-slate-500">{form.docNo}</p>
        </div>
        <div className="text-right">
          <span className="inline-block rounded border border-amber-200 bg-amber-50 px-2 py-1 text-[10px] text-amber-700">
            {t("draft")}
          </span>
          <p className="mt-3 text-[11px] text-slate-500">
            {form.date} · {form.version || "—"}
          </p>
        </div>
      </div>
      <table className="w-full table-fixed border-collapse text-center text-[11px] leading-relaxed [&_td]:break-words [&_td]:border [&_td]:border-slate-300 [&_td]:px-2 [&_td]:py-2 [&_th]:border [&_th]:border-slate-300 [&_th]:bg-slate-50 [&_th]:px-2 [&_th]:py-2 [&_th]:font-medium">
        <colgroup>
          {Array.from({ length: 8 }, (_, index) => (
            <col key={index} />
          ))}
        </colgroup>
        <tbody>
          {section("sectionBase")}
          <tr className={highlight("input")}>
            <th>{t("fields.model")}</th>
            <td colSpan={2}>{form.model}</td>
            <th colSpan={2}>{t("fields.drawings")}</th>
            <td colSpan={3} className="text-left">
              {form.drawings}
              {evidence("input")}
            </td>
          </tr>
          <tr>
            <th rowSpan={2}>{t("fields.fastener")}</th>
            <td colSpan={2} rowSpan={2}>
              {form.fastener}
            </td>
            <th colSpan={2}>{t("productRange")}</th>
            <td colSpan={3} className={highlight("calculation")}>
              {thicknessRange(form.conditions)} mm{evidence("calculation")}
            </td>
          </tr>
          <tr>
            <th colSpan={2}>{t("theoryRange")}</th>
            <td colSpan={3}>
              {matched && form.theoryMin && form.theoryMax ? `${form.theoryMin}–${form.theoryMax} mm` : pending}
            </td>
          </tr>
          <tr>
            <th>{t("applicableConditions")}</th>
            <th colSpan={2}>{t("entryTable")}</th>
            <th colSpan={2}>{t("exitTable")}</th>
            <th colSpan={3}>{t("totalTable")}</th>
          </tr>
          {form.conditions.map((condition, index) => (
            <tr key={condition.id} className={highlight("calculation")}>
              <td>({index + 1})</td>
              <td colSpan={2}>
                {condition.entryMaterial} ({condition.entryThickness})
              </td>
              <td colSpan={2}>
                {condition.exitMaterial} ({condition.exitThickness})
              </td>
              <td colSpan={3} className="font-mono font-medium">
                {thicknessText(conditionTotal(condition))}
              </td>
            </tr>
          ))}
          <tr>
            <th>{t("coupon")}</th>
            <td colSpan={2}>{coupon ? `${SOURCE.coupon.entryMaterial} (${form.couponEntry})` : pending}</td>
            <td colSpan={2}>{coupon ? `${SOURCE.coupon.exitMaterial} (${form.couponExit})` : pending}</td>
            <td>{coupon?.total ?? pending}</td>
            <th>{t("couponRange", { allowance: SOURCE.coupon.allowance })}</th>
            <td>{coupon?.range ?? pending}</td>
          </tr>
          {section("sectionQuality")}
          <tr>
            <th colSpan={2}>{t("fields.equipmentLocation")}</th>
            <td colSpan={2}>{value(form.equipmentLocation)}</td>
            <th>{t("fields.equipmentId")}</th>
            <td colSpan={3}>{value(form.equipmentId)}</td>
          </tr>
          {SOURCE.quality.map((row) => (
            <tr key={row.label} className={highlight(row.evidence)}>
              <th colSpan={2}>{row.label}</th>
              <td colSpan={2} className="whitespace-pre-line">
                {derived(row.value)}
              </td>
              <th>{t("standard")}</th>
              <td colSpan={3} className="text-left text-[10px] text-slate-500">
                {matched ? (
                  <>
                    <span className="select-all">{row.standard}</span>
                    {evidence(row.evidence)}
                    {row.note && <p>{row.note}</p>}
                  </>
                ) : (
                  pending
                )}
              </td>
            </tr>
          ))}
          {section("sectionProcess")}
          {(["tool", "toolLife", "gun", "hammerDie", "supportDie"] as const).map((field) => (
            <tr key={field} className={highlight("tool")}>
              <th colSpan={2}>{t(`fields.${field}`)}</th>
              <td colSpan={6} className="text-left">
                {field === "tool"
                  ? value(form[field])
                  : field === "toolLife"
                    ? toolDerived(form[field])
                    : derived(form[field])}
                {field === "tool" && evidence("tool")}
              </td>
            </tr>
          ))}
          {Array.from({ length: 5 }, (_, index) => {
            const left = PROCESS_FIELDS[index * 2];
            const right = PROCESS_FIELDS[index * 2 + 1];
            return (
              <tr key={left.field} className={highlight("process")}>
                <th colSpan={2}>
                  {t(`fields.${left.field}`)} / {left.unit}
                </th>
                <td colSpan={2}>
                  {derived(form[left.field])}
                  {index === 0 && evidence("process")}
                </td>
                <th colSpan={2}>
                  {t(`fields.${right.field}`)} / {right.unit}
                </th>
                <td colSpan={2}>{derived(form[right.field])}</td>
              </tr>
            );
          })}
          {section("sectionNotes")}
          <tr>
            <th>{t("remarks")}</th>
            <td colSpan={7} className="text-left">
              <p>
                {t("fields.part")}: {form.part}
              </p>
              {matched ? (
                SOURCE.notes.map((note, index) => (
                  <p key={note} className="mt-1">
                    {index + 1}. {note}
                  </p>
                ))
              ) : (
                <p className="mt-1 text-amber-700">{t("outOfScopeNote")}</p>
              )}
            </td>
          </tr>
          <tr>
            <th colSpan={2}>{t("author")}</th>
            <td colSpan={2}>{t("pendingSign")}</td>
            <th colSpan={2}>{t("reviewer")}</th>
            <td colSpan={2}>{t("pendingSign")}</td>
          </tr>
          <tr>
            <th colSpan={2}>{t("auditor")}</th>
            <td colSpan={2}>{t("pendingSign")}</td>
            <th colSpan={2}>{t("approver")}</th>
            <td colSpan={2}>{t("pendingSign")}</td>
          </tr>
          <tr>
            <th>{t("fields.version")}</th>
            <td>{value(form.version)}</td>
            <th colSpan={2}>{t("replacement")}</th>
            <td colSpan={4}>
              {matched ? <span className="select-all break-words">{SOURCE.previous.docNo}</span> : pending}
            </td>
          </tr>
          <tr>
            <th colSpan={2}>{t("changeDescription")}</th>
            <td colSpan={6} className="text-left">
              {matched ? t("revision", { version: SOURCE.form.version, prior: SOURCE.previous.version }) : pending}
            </td>
          </tr>
          {section("sectionTool")}
          {SOURCE.toolFeatures.map(([leftLabel, leftValue, rightLabel, rightValue]) => (
            <tr key={leftLabel}>
              <th colSpan={2}>{leftLabel}</th>
              <td colSpan={2}>{toolDerived(leftValue)}</td>
              <th colSpan={2}>{rightLabel}</th>
              <td colSpan={2}>{toolDerived(rightValue)}</td>
            </tr>
          ))}
          <tr>
            <td colSpan={8} className="!text-left text-slate-500">
              {t("toolNote")}
            </td>
          </tr>
        </tbody>
      </table>
      <footer className="mt-5 flex justify-between gap-4 text-[10px] leading-relaxed text-slate-400">
        <span>
          {t("reference")} · <span className="select-all break-words">{SOURCE.form.docNo}</span>
        </span>
        <span>{t("sourceNote")}</span>
      </footer>
    </article>
  );
}
