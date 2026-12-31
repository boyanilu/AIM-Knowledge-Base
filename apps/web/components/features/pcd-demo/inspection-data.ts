import { conditionTotal, couponRange, createSample, SOURCE, thicknessRange, thicknessText } from "./generate-data";

export type InspectionFileError = "errorEmpty" | "errorSize" | "errorType";

export interface InspectionFinding {
  id: "stack" | "speed" | "coverage" | "citation";
  level: "change" | "match" | "review";
  values: Record<string, string | number>;
}

export interface InspectionRun {
  startedAt: string;
  id: string;
}

export const MAX_FILE_BYTES = 20 * 1024 * 1024;
export const SAMPLE_PDF = `${SOURCE.form.docNo}.pdf`;
export const PREVIOUS_PDF = `${SOURCE.previous.docNo}.pdf`;

export function validateInspectionFile(file: Pick<File, "name" | "size">): InspectionFileError | null {
  if (file.size === 0) return "errorEmpty";
  if (file.size > MAX_FILE_BYTES) return "errorSize";
  if (!/\.(pdf|md)$/i.test(file.name)) return "errorType";
  return null;
}

export function getInspectionFindings(): InspectionFinding[] {
  // This is a replay of the two bundled revisions. Local file names and edited
  // drafts must never change which records the report claims to have checked.
  const form = createSample();
  const first = form.conditions[0];
  const previous = SOURCE.previous;
  const coupon = couponRange(form);
  const hole = SOURCE.quality.filter((row) => row.evidence === "hole");
  return [
    {
      id: "stack",
      level: "change",
      values: {
        entry: first.entryMaterial,
        exit: first.exitMaterial,
        entryMm: first.entryThickness,
        exitMm: first.exitThickness,
        priorEntry: previous.firstRow[0].toFixed(1),
        priorExit: previous.firstRow[1].toFixed(1),
        total: thicknessText(conditionTotal(first)),
        rows: form.conditions.length,
      },
    },
    {
      id: "speed",
      level: "change",
      values: {
        speed: form.spindle,
        priorSpeed: previous.spindle,
        delta: String(Number(form.spindle) - Number(previous.spindle)),
        feed: form.feed,
        machine: form.equipmentId,
        fastener: form.fastener,
        currentDate: form.date,
        priorDate: previous.date,
      },
    },
    {
      id: "coverage",
      level: "match",
      values: {
        material: SOURCE.coupon.entryMaterial,
        entryMm: form.couponEntry,
        exitMm: form.couponExit,
        total: coupon.total,
        allowance: SOURCE.coupon.allowance,
        range: coupon.range,
        product: thicknessRange(form.conditions),
        theory: `${form.theoryMin}–${form.theoryMax}`,
      },
    },
    {
      id: "citation",
      level: "review",
      values: {
        reference: hole[0].standard,
        items: hole.map((row) => `${row.label} ${row.value.split("\n")[0]}`).join(" · "),
      },
    },
  ];
}

export function countInspectionFindings(findings: InspectionFinding[]) {
  return {
    changes: findings.filter((finding) => finding.level === "change").length,
    matches: findings.filter((finding) => finding.level === "match").length,
    reviews: findings.filter((finding) => finding.level === "review").length,
  };
}
