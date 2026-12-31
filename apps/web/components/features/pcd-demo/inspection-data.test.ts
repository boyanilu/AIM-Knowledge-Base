import { readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

import { SOURCE } from "./generate-data";
import {
  MAX_FILE_BYTES,
  PREVIOUS_PDF,
  SAMPLE_PDF,
  countInspectionFindings,
  getInspectionFindings,
  validateInspectionFile,
} from "./inspection-data";

describe("inspection demo findings", () => {
  it("uses the complete PCD number as each preview filename", () => {
    expect(SOURCE.form.docNo).toBe("PCD-C919-NAS1097KE5-RI-06-001-B");
    expect(SOURCE.previous.docNo).toBe("PCD-C919-NAS1097KE5-RI-06-001-A");
    expect(SAMPLE_PDF).toBe(`${SOURCE.form.docNo}.pdf`);
    expect(PREVIOUS_PDF).toBe(`${SOURCE.previous.docNo}.pdf`);
    for (const name of [SAMPLE_PDF, PREVIOUS_PDF]) {
      const file = readFileSync(new URL(`../../../public/pcd/${name}`, import.meta.url));
      expect(file.subarray(0, 5).toString()).toBe("%PDF-");
    }
  });

  it("separates recorded changes, coupon coverage and unverified standard text", () => {
    const findings = getInspectionFindings();
    expect(countInspectionFindings(findings)).toEqual({ changes: 2, matches: 1, reviews: 1 });
    expect(findings).toMatchObject([
      {
        id: "stack",
        level: "change",
        values: { priorEntry: "2.0", priorExit: "1.4", entryMm: "1.8", exitMm: "1.6", total: "3.40" },
      },
      { id: "speed", level: "change", values: { priorSpeed: "4600", speed: "4800", delta: "200" } },
      { id: "coverage", level: "match", values: { product: "2.80–3.80", theory: "2.5–3.9", range: "2.40–5.60" } },
      {
        id: "citation",
        level: "review",
        values: { reference: "CPS2003", items: expect.stringContaining("5.74 mm ~ 5.99 mm") },
      },
    ]);
  });

  it.each([
    [{ name: "file.pdf", size: 0 }, "errorEmpty"],
    [{ name: "file.md", size: MAX_FILE_BYTES + 1 }, "errorSize"],
    [{ name: "file.html", size: 20 }, "errorType"],
    [{ name: "file.PDF", size: MAX_FILE_BYTES }, null],
    [{ name: "file.md", size: 20 }, null],
  ] as const)("validates file constraints before reading %j", (file, error) => {
    expect(validateInspectionFile(file)).toBe(error);
  });
});
