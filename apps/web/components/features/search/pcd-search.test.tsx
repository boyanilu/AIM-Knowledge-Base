/** @vitest-environment jsdom */
import * as React from "react";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { api } from "@/lib/api";
import type { PcdHit, PcdSearchResponse, Source } from "@/lib/types";
import messages from "@/messages/zh-CN.json";
import { PcdSearch } from "./pcd-search";

const t = messages.Pcd;
const source = { id: "s", name: "工况试验" };
const hit: PcdHit = {
  index_id: "index", source_id: "s", source_name: "工况试验", document_id: "d", filename: "sheet.pdf",
  code: "PCD-T1-FX5-RI-07-001-B", revision: "B", revision_state: "unknown", simulated: true, method: "ocr",
  outside_range: true, fastener: "FX5-5", device: "R-020-L01", drawings: [], references: { "窝径": "CPS2003" },
  page: 1, row_no: 1, total_mm: "3.4", raw: "original row", bbox: null,
  layers: [{ side: "entry", material: "M1", thickness_mm: "1.8" }, { side: "exit", material: "M2", thickness_mm: "1.6" }],
};
const response: PcdSearchResponse = {
  indexed_documents: 1, incomplete_documents: 1, document_count: 1, row_count: 2,
  issues: [{ source_name: source.name, filename: hit.filename, rejected_rows: [3] }],
  hits: [hit, { ...hit, row_no: 2 }], next_offset: null,
};
let container: HTMLElement;
let root: Root;

beforeEach(() => {
  vi.stubGlobal("IS_REACT_ACT_ENVIRONMENT", true);
  container = document.body.appendChild(document.createElement("div"));
  root = createRoot(container);
});

afterEach(async () => {
  await act(async () => root.unmount());
  container.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

async function render(scoped = true) {
  await act(async () => root.render(
    <NextIntlClientProvider locale="zh-CN" messages={messages} timeZone="UTC">
      <PcdSearch initialIdentifier=" FX5-5 " scope={scoped ? [source] : []} sources={[source as Source]} onBack={vi.fn()} />
    </NextIntlClientProvider>,
  ));
  return container.querySelector("form")!;
}

function select(form: HTMLFormElement, name: string, value: string) {
  const field = form.elements.namedItem(name) as HTMLSelectElement;
  act(() => {
    field.value = value;
    field.dispatchEvent(new Event("change", { bubbles: true }));
  });
}

it("keeps scope, omits disabled layers and groups duplicate conditions without losing row warnings", async () => {
  const search = vi.spyOn(api, "searchPcd").mockResolvedValue(response);
  const form = await render();
  (form.elements.namedItem("middle") as HTMLInputElement).value = "old";
  (form.elements.namedItem("entry_mm") as HTMLInputElement).value = "1.800";
  select(form, "layer_count", "2");
  await act(async () => form.requestSubmit());
  expect(search).toHaveBeenCalledWith({
    source_ids: ["s"], identifier: "FX5-5", layer_count: 2, entry_mm: "1.800",
    revision_mode: "all", offset: 0, page_size: 20,
  }, expect.any(AbortSignal));
  expect(container.querySelectorAll("article")).toHaveLength(1);
  expect(container.querySelectorAll("article button")).toHaveLength(2);
  expect(container.textContent).toContain(t.ocr);
  expect(container.textContent).toContain(t.range);
  expect(container.textContent).toContain("sheet.pdf · 未收录第 3 行");
  await act(async () => form.reset());
  expect(container.querySelector("article")).toBeNull();
  expect((form.elements.namedItem("identifier") as HTMLInputElement).value).toBe("");
});

it("cancels stale responses and only rebuilds one explicitly selected source in batches", async () => {
  const form = await render(false);
  let finish!: (value: PcdSearchResponse) => void;
  const search = vi.spyOn(api, "searchPcd").mockReturnValue(new Promise((done) => { finish = done; }));
  const index = vi.spyOn(api, "indexPcd")
    .mockResolvedValueOnce({ scanned: 10, indexed: 2, incomplete: 0, next_id: "cursor" })
    .mockResolvedValueOnce({ scanned: 1, indexed: 1, incomplete: 1, next_id: null });
  const button = () => Array.from(container.querySelectorAll("button")).find((b) => b.textContent === t.index)!;
  expect(button().disabled).toBe(true);
  await act(async () => form.requestSubmit());
  select(form, "source", source.id);
  expect(search.mock.calls[0][1]?.aborted).toBe(true);
  await act(async () => finish(response));
  expect(container.querySelector("article")).toBeNull();
  await act(async () => button().click());
  expect(index.mock.calls.map(([id, cursor]) => [id, cursor])).toEqual([["s", null], ["s", "cursor"]]);
  expect(container.textContent).toContain("已检查 11 份 PDF，索引了 3 份 PCD，1 份需复核");
});
