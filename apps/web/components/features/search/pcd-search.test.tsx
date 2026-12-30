/** @vitest-environment jsdom */
import * as React from "react";
import { act } from "react";
import { createRoot, type Root } from "react-dom/client";
import { NextIntlClientProvider } from "next-intl";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { api } from "@/lib/api";
import type { PcdHit, PcdIndexResponse, PcdSearchResponse, Source } from "@/lib/types";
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
  group_by: "document", result_count: 1,
  hits: [{ ...hit, rows: [hit, { ...hit, row_no: 2 }] }], next_offset: null,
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

it("defaults to one collapsed file and retains exact row previews and warnings", async () => {
  const search = vi.spyOn(api, "searchPcd").mockResolvedValue(response);
  const form = await render();
  (form.elements.namedItem("middle") as HTMLInputElement).value = "old";
  (form.elements.namedItem("entry_mm") as HTMLInputElement).value = "1.800";
  select(form, "layer_count", "2");
  await act(async () => form.requestSubmit());
  expect(search).toHaveBeenCalledWith({
    source_ids: ["s"], identifier: "FX5-5", layer_count: 2, entry_mm: "1.800",
    revision_mode: "all", group_by: "document", offset: 0, page_size: 10,
  }, expect.any(AbortSignal));
  expect(container.querySelectorAll("article")).toHaveLength(1);
  const rows = container.querySelector("article details") as HTMLDetailsElement;
  expect(rows.open).toBe(false);
  expect(rows.querySelector("summary")?.textContent).toContain("命中 2 行");
  expect(rows.querySelector("summary")?.textContent).toContain(t.reviewRange);
  await act(async () => rows.querySelector("summary")!.click());
  expect(rows.open).toBe(true);
  expect(container.querySelectorAll("article button")).toHaveLength(2);
  expect(container.textContent).toContain(t.ocr);
  expect(container.textContent).toContain(t.range);
  expect(container.textContent).toContain("sheet.pdf · 未收录第 3 行");
  await act(async () => form.reset());
  expect(container.querySelector("article")).toBeNull();
  expect((form.elements.namedItem("identifier") as HTMLInputElement).value).toBe("");
});

it("paginates by file, switches to rows or distinct values and resets to files", async () => {
  const search = vi.spyOn(api, "searchPcd")
    .mockResolvedValueOnce({ ...response, result_count: 11, document_count: 11, row_count: 73, next_offset: 10 })
    .mockResolvedValueOnce({ ...response, result_count: 11, document_count: 11, row_count: 73 })
    .mockResolvedValueOnce({ ...response, group_by: "row", result_count: 2, hits: [hit, { ...hit, row_no: 2 }] })
    .mockResolvedValueOnce({ ...response, group_by: "total_mm", hits: [{ ...hit, value: "3.4", document_count: 1, row_count: 2 }] })
    .mockResolvedValueOnce({ ...response, group_by: "middle", result_count: 0, hits: [] })
    .mockRejectedValueOnce(new Error("offline"));
  const form = await render();
  const submit = () => act(async () => form.requestSubmit());
  (container.querySelector("[aria-live]") as HTMLElement).scrollIntoView = vi.fn();
  await submit();
  expect(container.textContent).toContain("1 / 2");
  await act(async () => Array.from(container.querySelectorAll("button")).find(b => b.textContent === t.next)!.click());
  expect(search.mock.calls[1][0]).toMatchObject({ offset: 10, group_by: "document", identifier: "FX5-5" });
  expect(container.textContent).toContain("2 / 2");
  select(form, "group_by", "row");
  await submit();
  expect(search.mock.calls[2][0]).toMatchObject({ offset: 0, group_by: "row" });
  expect(container.querySelectorAll("article")).toHaveLength(2);
  select(form, "group_by", "total_mm");
  await submit();
  expect(container.querySelector("article h3")?.textContent).toBe("3.4 mm");
  expect(container.textContent).toContain("总厚度共 1 种");
  select(form, "group_by", "middle");
  await submit();
  expect(container.textContent).toContain(t.noValues);
  await act(async () => form.reset());
  await submit();
  expect(search.mock.calls[5][0].group_by).toBe("document");
  expect(container.querySelector("[role=alert]")?.textContent).toBe("offline");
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
  expect(container.textContent).toContain(t.loading);
  select(form, "source", source.id);
  expect(search.mock.calls[0][1]?.aborted).toBe(true);
  await act(async () => finish(response));
  expect(container.querySelector("article")).toBeNull();
  await act(async () => button().click());
  expect(index.mock.calls.map(([id, cursor]) => [id, cursor])).toEqual([["s", null], ["s", "cursor"]]);
  expect(container.textContent).toContain("已检查 11 份 PDF，索引了 3 份 PCD，1 份需复核");
});

function indexButton(label: string) {
  return Array.from(container.querySelectorAll("button")).find(button => button.textContent === label)!;
}

it.each(["success", "failure"])("keeps results and in-flight searches made after a build starts on %s", async outcome => {
  const form = await render();
  let finishBuild!: () => void;
  vi.spyOn(api, "indexPcd").mockReturnValue(new Promise<PcdIndexResponse>((resolve, reject) => {
    finishBuild = () => outcome === "failure"
      ? reject(new Error("offline"))
      : resolve({ scanned: 1, indexed: 1, incomplete: 0, next_id: null });
  }));
  let finishSearch!: (result: PcdSearchResponse) => void;
  const search = vi.spyOn(api, "searchPcd").mockResolvedValueOnce(response)
    .mockReturnValueOnce(new Promise((resolve) => { finishSearch = resolve; }));
  await act(async () => indexButton(t.index).click());
  await act(async () => form.requestSubmit());
  expect(container.querySelectorAll("article")).toHaveLength(1);
  await act(async () => form.requestSubmit());
  await act(async () => finishBuild());
  expect(container.querySelectorAll("article")).toHaveLength(1);
  expect(search.mock.calls[1][1]?.aborted).toBe(false);
  await act(async () => finishSearch({ ...response, group_by: "row", hits: [hit, { ...hit, row_no: 2 }] }));
  expect(container.querySelectorAll("article")).toHaveLength(2);
});

it("rechecks the full publication scope with the same build ID on retry and a new ID on restart", async () => {
  await render();
  const first = { scanned: 10, indexed: 10, incomplete: 0, next_id: "cursor" };
  const index = vi.spyOn(api, "indexPcd")
    .mockResolvedValueOnce(first).mockRejectedValueOnce(new Error("timeout"))
    .mockResolvedValueOnce(first).mockRejectedValueOnce(new Error("timeout"))
    .mockResolvedValueOnce(first).mockResolvedValueOnce({ ...first, next_id: null });
  await act(async () => indexButton(t.index).click());
  expect(container.textContent).toContain("timeout");
  await act(async () => indexButton(t.retryIndex).click());
  const buildId = index.mock.calls[0][3];
  expect(buildId).toBeTruthy();
  expect(index.mock.calls.map(([, cursor, , id]) => [cursor, id])).toEqual([
    [null, buildId], ["cursor", buildId], [null, buildId], ["cursor", buildId],
  ]);
  await act(async () => indexButton(t.restartIndex).click());
  expect(index.mock.calls[4][3]).not.toBe(buildId);
  expect(index.mock.calls[4][3]).toBe(index.mock.calls[5][3]);
  expect(container.textContent).toContain("已检查 20 份 PDF，索引了 20 份 PCD");
  expect(container.textContent).not.toContain(t.retryIndex);
});
