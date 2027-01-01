import source from "./generate-source.json";

export type Condition = {
  id: string;
  entryMaterial: string;
  entryThickness: string;
  exitMaterial: string;
  exitThickness: string;
};

export type GenerateForm = {
  model: string;
  docNo: string;
  version: string;
  date: string;
  part: string;
  drawings: string;
  fastener: string;
  theoryMin: string;
  theoryMax: string;
  couponEntry: string;
  couponExit: string;
  equipmentLocation: string;
  equipmentId: string;
  tool: string;
  toolLife: string;
  gun: string;
  hammerDie: string;
  supportDie: string;
  spindle: string;
  feed: string;
  countersinkSpeed: string;
  countersinkFeed: string;
  pressureForce: string;
  supportForce: string;
  airPressure: string;
  rivetForce: string;
  pushPressure: string;
  hammerTime: string;
  conditions: Condition[];
};

export const SOURCE = source;
export type Evidence = (typeof source.evidence)[number];
export type TextField = Exclude<keyof GenerateForm, "conditions">;
export const PROCESS_FIELDS: { field: TextField; unit: string }[] = [
  { field: "spindle", unit: "r/min" },
  { field: "feed", unit: "mm/min" },
  { field: "countersinkSpeed", unit: "r/min" },
  { field: "countersinkFeed", unit: "mm/min" },
  { field: "pressureForce", unit: "N" },
  { field: "supportForce", unit: "N" },
  { field: "airPressure", unit: "MPa" },
  { field: "rivetForce", unit: "N" },
  { field: "pushPressure", unit: "MPa" },
  { field: "hammerTime", unit: "s" },
];

function localDate(): string {
  const now = new Date();
  return `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, "0")}-${String(now.getDate()).padStart(2, "0")}`;
}

export function blankCondition(id: string): Condition {
  return { id, entryMaterial: "", entryThickness: "", exitMaterial: "", exitThickness: "" };
}

export function createSample(): GenerateForm {
  return {
    ...source.form,
    conditions: source.thicknesses.map(([entry, exit], index) => ({
      id: `sample-${index}`,
      entryMaterial: source.entryMaterial,
      exitMaterial: source.exitMaterial,
      entryThickness: String(entry),
      exitThickness: String(exit),
    })),
  };
}

export function createBlank(): GenerateForm {
  const sample = createSample();
  return Object.fromEntries(
    Object.entries(sample).map(([key]) => [
      key,
      key === "conditions" ? [blankCondition("initial")] : key === "date" ? localDate() : "",
    ]),
  ) as GenerateForm;
}

export function positiveNumber(value: string): boolean {
  return value.trim() !== "" && Number.isFinite(Number(value)) && Number(value) > 0;
}

export function conditionTotal(condition: Condition): number {
  return Math.round((Number(condition.entryThickness) + Number(condition.exitThickness)) * 1000) / 1000;
}

export function thicknessText(value: number): string {
  return Math.abs(value - Math.round(value * 100) / 100) < 1e-8 ? value.toFixed(2) : value.toFixed(3);
}

export function thicknessRange(conditions: Condition[]): string {
  const totals = conditions.map(conditionTotal);
  return `${thicknessText(Math.min(...totals))}–${thicknessText(Math.max(...totals))}`;
}

// Match the normalization of the indexed equipment and material identifiers in parsing/pcd.py.
function identifier(value: string): string {
  return value
    .normalize("NFKC")
    .trim()
    .toUpperCase()
    .replace(/\s*[-‐‑‒–—−﹣]\s*/g, "-");
}

export function matchesCase(form: GenerateForm): boolean {
  return (
    (["model", "docNo", "version", "fastener", "equipmentId"] as const).every(
      (field) => identifier(form[field]) === source.form[field],
    ) &&
    form.conditions.length > 0 &&
    form.conditions.every(
      (condition) =>
        identifier(condition.entryMaterial) === source.entryMaterial &&
        identifier(condition.exitMaterial) === source.exitMaterial &&
        source.thicknesses.some(
          ([entry, exit]) => Number(condition.entryThickness) === entry && Number(condition.exitThickness) === exit,
        ),
    )
  );
}

export function matchesToolCase(form: GenerateForm): boolean {
  return matchesCase(form) && form.tool.trim() === source.form.tool;
}

export function couponRange(form: GenerateForm) {
  const total = Math.round((Number(form.couponEntry) + Number(form.couponExit)) * 1000) / 1000;
  const { allowance } = source.coupon;
  return {
    total: thicknessText(total),
    range: `${thicknessText(total - allowance)}–${thicknessText(total + allowance)}`,
  };
}

export function validateForm(
  form: GenerateForm,
): { field: string; code: "required" | "positive" | "range" | "precision" } | null {
  for (const field of ["model", "docNo", "part", "drawings", "fastener"] as const) {
    if (!form[field].trim()) return { field, code: "required" };
  }
  for (let index = 0; index < form.conditions.length; index++) {
    const condition = form.conditions[index];
    for (const field of ["entryMaterial", "exitMaterial"] as const) {
      if (!condition[field].trim()) return { field: `condition-${index}-${field}`, code: "required" };
    }
    for (const field of ["entryThickness", "exitThickness"] as const) {
      if (!positiveNumber(condition[field])) return { field: `condition-${index}-${field}`, code: "positive" };
      const microns = Number(condition[field]) * 1000;
      if (microns < 1 || Math.abs(microns - Math.round(microns)) > 1e-7) {
        return { field: `condition-${index}-${field}`, code: "precision" };
      }
    }
  }
  if (!form.conditions.length) return { field: "conditions", code: "required" };
  for (const field of [
    "theoryMin",
    "theoryMax",
    "couponEntry",
    "couponExit",
    "toolLife",
    ...PROCESS_FIELDS.map((item) => item.field),
  ] as const) {
    if (form[field] && !positiveNumber(form[field])) return { field, code: "positive" };
  }
  if (form.theoryMin && form.theoryMax && Number(form.theoryMin) > Number(form.theoryMax))
    return { field: "theoryMin", code: "range" };
  return null;
}
