import { describe, expect, it } from "vitest";
import {
  conditionTotal,
  couponRange,
  createBlank,
  createSample,
  matchesCase,
  matchesToolCase,
  SOURCE,
  thicknessRange,
  thicknessText,
  validateForm,
} from "./generate-data";

describe("PCD generation data", () => {
  it("retains all seven material/thickness pairs and derives the product range", () => {
    const form = createSample();
    expect(form).toMatchObject({
      model: "C919",
      docNo: "PCD-C919-NAS1097KE5-RI-06-001-B",
      date: "2026-01-08",
      version: "B",
      fastener: "NAS1097KE5-5",
      equipmentId: "DRHRS-9020-L01",
    });
    expect(form.conditions.map((row) => [row.entryThickness, row.exitThickness, conditionTotal(row)])).toEqual([
      ["1.8", "1.6", 3.4],
      ["2.2", "1.6", 3.8],
      ["1.8", "1.8", 3.6],
      ["1.8", "1.4", 3.2],
      ["2.2", "1.4", 3.6],
      ["1.6", "1.2", 2.8],
      ["1.6", "1.6", 3.2],
    ]);
    expect(thicknessRange(form.conditions)).toBe("2.80–3.80");
    expect(validateForm(form)).toBeNull();
    expect(matchesCase(form)).toBe(true);
  });

  it("keeps the coupon and its material separate from the product stack", () => {
    const form = createSample();
    expect(form.conditions[0]).toMatchObject({ entryMaterial: "2060-T8E30", exitMaterial: "2099-T83" });
    expect(SOURCE.coupon).toEqual({ entryMaterial: "2060-T8E30", exitMaterial: "2060-T8E30", allowance: 1.6 });
    expect(couponRange(form)).toEqual({ total: "4.00", range: "2.40–5.60" });
  });

  it("rejects cross-row pairs and a historical split with the same total", () => {
    const form = createSample();
    form.conditions[1].exitThickness = "1.2";
    expect(matchesCase(form)).toBe(false);
    const historical = createSample();
    Object.assign(historical.conditions[0], { entryThickness: "2.0", exitThickness: "1.4" });
    expect(conditionTotal(historical.conditions[0])).toBe(3.4);
    expect(matchesCase(historical)).toBe(false);
  });

  it.each(["0", "-1", "", "NaN", "Infinity"])("rejects invalid condition thickness %s", (value) => {
    const form = createSample();
    form.conditions[0].entryThickness = value;
    expect(validateForm(form)).toEqual({ field: "condition-0-entryThickness", code: "positive" });
  });

  it("validates required product fields and returns a focusable field name", () => {
    expect(validateForm(createBlank())).toEqual({ field: "model", code: "required" });
    const form = createSample();
    form.conditions[2].exitMaterial = " ";
    expect(validateForm(form)).toEqual({ field: "condition-2-exitMaterial", code: "required" });
  });

  it("preserves the complete reference numbers of all 13 control items", () => {
    expect(SOURCE.quality.map((row) => row.standard)).toEqual([
      "CPS2003",
      "CPS2003",
      "CPS2003",
      "CPS2010",
      "CPS0310",
      "CPS2010",
      "CPS2010",
      "CPS3001",
      "CPS2101",
      "E-C112JY004",
      "CPS2101",
      "CPS2101",
      "CPS2160",
    ]);
  });

  it("only applies revision B references to matching identifiers, equipment and material", () => {
    const form = createSample();
    expect(matchesCase({ ...form, equipmentId: "ＤＲＨＲＳ‑9020 - l01", fastener: "nas1097ke5-5" })).toBe(true);
    expect(matchesCase({ ...form, fastener: "NAS1097KE55" })).toBe(false);
    expect(matchesCase({ ...form, equipmentId: "DRHRS-9020-L1" })).toBe(false);
    expect(matchesCase({ ...form, version: "A" })).toBe(false);
    expect(matchesCase({ ...form, docNo: SOURCE.previous.docNo })).toBe(false);
    form.conditions[0].entryMaterial = "2099-T83";
    expect(matchesCase(form)).toBe(false);
  });

  it("keeps generated snapshots independent from subsequent form editing", () => {
    const form = createSample();
    const snapshot = structuredClone(form);
    form.conditions[0].entryThickness = "1.6";
    expect(conditionTotal(snapshot.conditions[0])).toBe(3.4);
    expect(conditionTotal(form.conditions[0])).toBe(3.2);
    expect(snapshot).not.toEqual(form);
  });

  it("does not derive reference tool features or lifetime for a changed tool", () => {
    const form = createSample();
    expect(matchesToolCase(form)).toBe(true);
    form.tool = "alternative-tool";
    expect(matchesCase(form)).toBe(true);
    expect(matchesToolCase(form)).toBe(false);
    expect(form.tool).toBe("alternative-tool");
  });

  it("rejects inverted theoretical limits and invalid process parameters", () => {
    const form = createSample();
    form.theoryMin = "5";
    expect(validateForm(form)?.code).toBe("range");
    form.theoryMin = "2.5";
    form.airPressure = "-0.2";
    expect(validateForm(form)).toEqual({ field: "airPressure", code: "positive" });
  });

  it("preserves supported precision and rejects thickness that would round away", () => {
    const form = createSample();
    form.conditions[0].entryThickness = "1.234";
    expect(validateForm(form)).toBeNull();
    expect(thicknessText(conditionTotal(form.conditions[0]))).toBe("2.834");
    form.conditions[0].entryThickness = "0.0001";
    expect(validateForm(form)?.code).toBe("precision");
  });
});
